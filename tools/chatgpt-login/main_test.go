package main

import (
	"bytes"
	"context"
	"crypto"
	"crypto/aes"
	"crypto/cipher"
	"crypto/ecdh"
	"crypto/rand"
	"crypto/rsa"
	"crypto/sha256"
	"encoding/binary"
	"encoding/json"
	"io"
	"math/big"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"strings"
	"testing"
	"time"
)

type transportFunc func(*http.Request) (*http.Response, error)

func (f transportFunc) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }
func jsonResponse(data any) *http.Response {
	raw, _ := json.Marshal(data)
	return &http.Response{StatusCode: 200, Header: make(http.Header), Body: io.NopCloser(bytes.NewReader(raw))}
}
func testTicket() Ticket {
	key, _ := ecdh.P256().GenerateKey(rand.Reader)
	return Ticket{ID: strings.Repeat("a", 32), Origin: "https://aevora.example", Capability: strings.Repeat("c", 43), PublicKey: b64.EncodeToString(key.PublicKey().Bytes()), ExpiresAt: float64(time.Now().Add(10 * time.Minute).Unix())}
}
func signedIdentity(key *rsa.PrivateKey, claims map[string]any, alg string) string {
	header, _ := json.Marshal(map[string]string{"kid": "synthetic-key", "alg": alg})
	payload, _ := json.Marshal(claims)
	text := b64.EncodeToString(header) + "." + b64.EncodeToString(payload)
	digest := sha256.Sum256([]byte(text))
	signature, _ := rsa.SignPKCS1v15(rand.Reader, key, crypto.SHA256, digest[:])
	return text + "." + b64.EncodeToString(signature)
}
func jwks(key *rsa.PrivateKey) map[string]any {
	return map[string]any{"keys": []any{map[string]any{"kid": "synthetic-key", "kty": "RSA", "n": b64.EncodeToString(key.N.Bytes()), "e": b64.EncodeToString(big.NewInt(int64(key.E)).Bytes())}}}
}
func TestTicketAndCleanInstalledBinary(t *testing.T) {
	ticket := testTicket()
	raw, _ := json.Marshal(ticket)
	executable := []byte("MZ synthetic")
	data := append(append([]byte{}, executable...), raw...)
	data = binary.BigEndian.AppendUint32(data, uint32(len(raw)))
	data = append(data, []byte(trailerMagic)...)
	got, clean, err := readTicket(nil, data)
	if err != nil || got.ID != ticket.ID || !bytes.Equal(clean, executable) {
		t.Fatal("download ticket not stripped from installed program", err)
	}
	uri := "aevora-chatgpt://connect?" + url.Values{"ticket": {b64.EncodeToString(raw)}}.Encode()
	got, clean, err = readTicket([]string{uri}, executable)
	if err != nil || got.ID != ticket.ID || !bytes.Equal(clean, executable) {
		t.Fatal(err)
	}
	if _, _, err = readTicket([]string{uri + "&ticket=duplicate"}, executable); err == nil {
		t.Fatal("duplicate ticket accepted")
	}
	for _, origin := range []string{"http://example.com", "https://user:secret@example.com", "https://example.com/path", "file:///test"} {
		ticket.Origin = origin
		if validateTicket(ticket) == nil {
			t.Fatal("invalid origin accepted", origin)
		}
	}
	ticket = testTicket()
	ticket.ExpiresAt = float64(time.Now().Add(-time.Minute).Unix())
	if validateTicket(ticket) == nil {
		t.Fatal("expired ticket accepted")
	}
}
func TestSignedIdentityChecks(t *testing.T) {
	key, _ := rsa.GenerateKey(rand.Reader, 2048)
	original := httpClient
	defer func() { httpClient = original }()
	httpClient = &http.Client{Transport: transportFunc(func(r *http.Request) (*http.Response, error) {
		if r.URL.String() != issuer+"/.well-known/jwks.json" {
			t.Fatal("wrong JWKS")
		}
		return jsonResponse(jwks(key)), nil
	})}
	claims := func() map[string]any {
		return map[string]any{"iss": issuer, "aud": "oaiapp_test", "sub": "test-user", "nonce": "expected-nonce", "iat": float64(time.Now().Unix()), "exp": float64(time.Now().Add(time.Hour).Unix())}
	}
	if _, err := verifyIdentity(context.Background(), signedIdentity(key, claims(), "RS256"), "oaiapp_test", "expected-nonce"); err != nil {
		t.Fatal(err)
	}
	cases := []struct {
		name, key string
		value     any
	}{{"nonce", "nonce", "wrong"}, {"audience", "aud", "wrong"}, {"issuer", "iss", "https://evil.invalid"}, {"expiry", "exp", float64(time.Now().Add(-time.Hour).Unix())}, {"future-iat", "iat", float64(time.Now().Add(time.Hour).Unix())}, {"missing-subject", "sub", nil}}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			c := claims()
			c[tc.key] = tc.value
			if _, err := verifyIdentity(context.Background(), signedIdentity(key, c, "RS256"), "oaiapp_test", "expected-nonce"); err == nil {
				t.Fatal("invalid identity accepted")
			}
		})
	}
	if _, err := verifyIdentity(context.Background(), signedIdentity(key, claims(), "HS256"), "oaiapp_test", "expected-nonce"); err == nil {
		t.Fatal("wrong algorithm accepted")
	}
	token := signedIdentity(key, claims(), "RS256")
	token = token[:len(token)-30] + strings.Repeat("x", 30)
	if _, err := verifyIdentity(context.Background(), token, "oaiapp_test", "expected-nonce"); err == nil {
		t.Fatal("bad signature accepted")
	}
}
func decryptEnvelope(t *testing.T, key *ecdh.PrivateKey, ticket Ticket, raw []byte) map[string]any {
	t.Helper()
	var env map[string]string
	if json.Unmarshal(raw, &env) != nil {
		t.Fatal("bad envelope")
	}
	pub, _ := b64.DecodeString(env["public_key"])
	peer, err := ecdh.P256().NewPublicKey(pub)
	if err != nil {
		t.Fatal(err)
	}
	shared, _ := key.ECDH(peer)
	derived := sha256.Sum256(append(append(shared, []byte(keyContext)...), []byte(ticket.ID)...))
	block, _ := aes.NewCipher(derived[:])
	gcm, _ := cipher.NewGCM(block)
	nonce, _ := b64.DecodeString(env["nonce"])
	body, _ := b64.DecodeString(env["ciphertext"])
	plain, err := gcm.Open(nil, nonce, body, []byte(ticket.ID))
	if err != nil {
		t.Fatal(err)
	}
	var record map[string]any
	if json.Unmarshal(plain, &record) != nil {
		t.Fatal("bad record")
	}
	return record
}
func TestEncryptedHandoffInteroperability(t *testing.T) {
	key, _ := ecdh.P256().GenerateKey(rand.Reader)
	ticket := testTicket()
	ticket.PublicKey = b64.EncodeToString(key.PublicKey().Bytes())
	record := map[string]any{"client_id": "oaiapp_synthetic", "subject": "synthetic-user", "access_token": "synthetic-only-token"}
	body, err := encryptRecord(ticket, record)
	if err != nil {
		t.Fatal(err)
	}
	if decryptEnvelope(t, key, ticket, body)["access_token"] != record["access_token"] {
		t.Fatal("handoff mismatch")
	}
	if bytes.Contains(body, []byte("synthetic-only-token")) {
		t.Fatal("plaintext credential exposed")
	}
	// Optional cross-language test evidence; only synthetic material, never in release.
	if path := os.Getenv("AEVORA_LOGIN_TEST_VECTOR"); path != "" {
		raw, _ := json.Marshal(map[string]any{"private_key": b64.EncodeToString(key.Bytes()), "id": ticket.ID, "envelope": json.RawMessage(body), "record": record})
		if err = os.WriteFile(path, raw, 0600); err != nil {
			t.Fatal(err)
		}
	}
}
func TestFullLocalBrowserCallbackAndHandoff(t *testing.T) {
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	key, _ := rsa.GenerateKey(rand.Reader, 2048)
	handoffKey, _ := ecdh.P256().GenerateKey(rand.Reader)
	ticket := testTicket()
	ticket.PublicKey = b64.EncodeToString(handoffKey.PublicKey().Bytes())
	received := make(chan map[string]any, 1)
	backend := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Aevora-Login "+ticket.Capability {
			t.Error("wrong one-time capability")
		}
		if strings.HasSuffix(r.URL.Path, "/status") {
			io.WriteString(w, `{"state":"authorizing"}`)
			return
		}
		if !strings.HasSuffix(r.URL.Path, "/complete") {
			t.Error("unexpected route")
		}
		raw, _ := io.ReadAll(r.Body)
		received <- decryptEnvelope(t, handoffKey, ticket, raw)
		io.WriteString(w, `{"connected":true}`)
	}))
	defer backend.Close()
	ticket.Origin = backend.URL
	oldClient, oldOpen, oldVisibility := httpClient, openBrowser, resultVisibility
	defer func() { httpClient = oldClient; openBrowser = oldOpen; resultVisibility = oldVisibility }()
	resultVisibility = 0
	var authorization url.Values
	httpClient = &http.Client{Transport: transportFunc(func(r *http.Request) (*http.Response, error) {
		if r.URL.Host != "auth.openai.com" {
			return http.DefaultTransport.RoundTrip(r)
		}
		if strings.HasSuffix(r.URL.Path, "/jwks.json") {
			return jsonResponse(jwks(key)), nil
		}
		if r.URL.Path != "/api/accounts/oauth/token" {
			t.Fatal("unexpected official endpoint")
		}
		r.ParseForm()
		digest := sha256.Sum256([]byte(r.Form.Get("code_verifier")))
		if b64.EncodeToString(digest[:]) != authorization.Get("code_challenge") || r.Form.Get("redirect_uri") != authorization.Get("redirect_uri") {
			t.Fatal("PKCE or redirect mismatch")
		}
		claims := map[string]any{"iss": issuer, "aud": "oaiapp_test", "sub": "test-user", "email": "test@example.invalid", "nonce": authorization.Get("nonce"), "iat": float64(time.Now().Unix()), "exp": float64(time.Now().Add(time.Hour).Unix())}
		return jsonResponse(map[string]any{"access_token": "synthetic-access", "refresh_token": "synthetic-refresh", "id_token": signedIdentity(key, claims, "RS256"), "expires_in": 3600, "scope": scopes}), nil
	})}
	openBrowser = func(address string) error {
		parsed, _ := url.Parse(address)
		if parsed.Host != "auth.openai.com" {
			t.Fatal("non-official authorization host")
		}
		authorization = parsed.Query()
		if authorization.Get("client_id") != "dynamic_agent_client" || authorization.Get("agent_name_hint") != "Aevora" || !strings.HasPrefix(authorization.Get("ext_agent_host_id"), "urn:uuid:") {
			t.Fatal("registration not Aevora-owned")
		}
		callback, _ := url.Parse(authorization.Get("redirect_uri"))
		callback.RawQuery = url.Values{"state": {"wrong-state"}, "code": {"synthetic-code"}, "client_id": {"oaiapp_test"}}.Encode()
		response, err := http.Get(callback.String())
		if err != nil {
			return err
		}
		response.Body.Close()
		if response.StatusCode != 400 {
			t.Fatal("wrong-state callback accepted")
		}
		callback.RawQuery = url.Values{"state": {authorization.Get("state")}, "code": {"synthetic-code"}, "client_id": {"oaiapp_test"}}.Encode()
		response, err = http.Get(callback.String())
		if err != nil {
			return err
		}
		raw, _ := io.ReadAll(response.Body)
		response.Body.Close()
		if strings.Contains(string(raw), "synthetic-code") {
			t.Fatal("authorization code leaked into status page")
		}
		return nil
	}
	if err := runLogin(ticket); err != nil {
		t.Fatal(err)
	}
	select {
	case record := <-received:
		if record["refresh_token"] != "synthetic-refresh" || record["subject"] != "test-user" {
			t.Fatal("wrong account handoff")
		}
	default:
		t.Fatal("no encrypted handoff received")
	}
	// The only local persistent setting is host identity, never an account token.
	root, _ := platformStateDir()
	data, _ := os.ReadFile(root + "/Aevora/Login/host-id")
	if !strings.HasPrefix(string(data), "urn:uuid:") {
		t.Fatal("host identity missing")
	}
}
func TestUpstreamErrorDoesNotLeakBody(t *testing.T) {
	old := httpClient
	defer func() { httpClient = old }()
	httpClient = &http.Client{Transport: transportFunc(func(*http.Request) (*http.Response, error) {
		return &http.Response{StatusCode: 403, Header: make(http.Header), Body: io.NopCloser(strings.NewReader(`{"error":"private-oauth-token"}`))}, nil
	})}
	_, err := jsonRequest(context.Background(), "GET", issuer+"/test", nil, "", "")
	if err == nil || strings.Contains(err.Error(), "private-oauth-token") {
		t.Fatal("unsafe upstream error")
	}
}

func TestPendingRegistrationRetainsOnlyMetadata(t *testing.T) {
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	ticket := testTicket()
	if pendingRegistration(ticket, "") != "" {
		t.Fatal("unexpected registration")
	}
	pendingRegistration(ticket, "oaiapp_saved")
	if pendingRegistration(ticket, "") != "oaiapp_saved" {
		t.Fatal("issued client ID lost on retry")
	}
	other := ticket
	other.Origin = "https://other.example"
	if pendingRegistration(other, "") != "" {
		t.Fatal("registration crossed server origins")
	}
	root, _ := platformStateDir()
	data, _ := os.ReadFile(root + "/Aevora/Login/pending-registration.json")
	if strings.Contains(string(data), "token") || strings.Contains(string(data), "capability") {
		t.Fatal("credential persisted locally")
	}
	clearPendingRegistration()
	if pendingRegistration(ticket, "") != "" {
		t.Fatal("completed registration not cleared")
	}
}

func TestProviderFailureIsActionableAndCurated(t *testing.T) {
	err := safeProviderFailure(403, []byte(`{"error":{"code":"subscription_sharing_user_not_eligible","message":"private-server-body"}}`))
	failure, ok := err.(*authFailure)
	if !ok || failure.Code != "account_not_eligible" || strings.Contains(err.Error(), "private-server-body") {
		t.Fatal("unsafe eligibility message")
	}
}
