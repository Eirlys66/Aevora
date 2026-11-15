// Aevora's local OAuth receiver. Standard library only; never stores account tokens.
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
	"crypto/subtle"
	"encoding/base64"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"html"
	"io"
	"math/big"
	"net"
	"net/http"
	"net/netip"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"sync"
	"time"
)

const issuer = "https://auth.openai.com"
const resource = "https://api.openai.com/v1"
const planScope = "chatgpt.tokens.use.direct"
const scopes = "openid profile email offline_access resource.invoke " + planScope
const trailerMagic = "AEVORA_LOGIN_V1!"
const keyContext = "Aevora ChatGPT login v1"
const maxBody = 2 * 1024 * 1024

var b64 = base64.RawURLEncoding
var clientIDPattern = regexp.MustCompile(`^[A-Za-z0-9_-]{1,200}$`)
var idPattern = regexp.MustCompile(`^[a-f0-9]{32}$`)
var httpClient = &http.Client{Timeout: 30 * time.Second, Transport: &http.Transport{Proxy: systemProxy}, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
var openBrowser = platformOpenBrowser
var resultVisibility = 8 * time.Second
var errHandled = errors.New("login ended; result already displayed")

// The ticket authorizes one login result only. It contains no Aevora API token.
type Ticket struct {
	ID         string  `json:"id"`
	Origin     string  `json:"origin"`
	Capability string  `json:"capability"`
	PublicKey  string  `json:"public_key"`
	ExpiresAt  float64 `json:"expires_at"`
	ClientID   string  `json:"client_id"`
	Subject    string  `json:"subject"`
	NewAccount bool    `json:"new_account"`
}

func validateTicket(t Ticket) error {
	u, err := url.Parse(t.Origin)
	if err != nil || u.User != nil || u.RawQuery != "" || u.Fragment != "" || u.Path != "" || u.Hostname() == "" {
		return errors.New("Aevora 地址无效，请重新下载登录程序。")
	}
	local := u.Hostname() == "localhost"
	if ip, e := netip.ParseAddr(u.Hostname()); e == nil {
		local = ip.IsLoopback() || netip.MustParsePrefix("100.64.0.0/10").Contains(ip)
	}
	if u.Scheme != "https" && !(u.Scheme == "http" && local) {
		return errors.New("请通过安全的 Aevora 地址重新登录。")
	}
	key, e := b64.DecodeString(t.PublicKey)
	if !idPattern.MatchString(t.ID) || len(t.Capability) < 32 || len(t.Capability) > 128 || e != nil || len(key) != 65 || t.ExpiresAt < float64(time.Now().Unix()) || t.ExpiresAt > float64(time.Now().Add(11*time.Minute).Unix()) {
		return errors.New("这次登录已过期或无效，请回到 Aevora 重新点击登录。")
	}
	if t.ClientID != "" && (!clientIDPattern.MatchString(t.ClientID) || t.ClientID == "dynamic_agent_client" || t.Subject == "") {
		return errors.New("重新登录的账号信息无效。")
	}
	return nil
}

func splitTicket(binaryData []byte) ([]byte, []byte, error) {
	n := len(binaryData)
	tail := len(trailerMagic) + 4
	if n < tail || string(binaryData[n-len(trailerMagic):]) != trailerMagic {
		return binaryData, nil, errors.New("请从 Aevora 的「登录 ChatGPT」入口打开此程序。")
	}
	size := int(binary.BigEndian.Uint32(binaryData[n-tail : n-len(trailerMagic)]))
	if size <= 0 || size > 16384 || size > n-tail {
		return nil, nil, errors.New("登录文件无效，请重新下载。")
	}
	return binaryData[:n-tail-size], binaryData[n-tail-size : n-tail], nil
}

func readTicket(args []string, executable []byte) (Ticket, []byte, error) {
	clean, raw, overlayErr := splitTicket(executable)
	if len(args) > 0 {
		if len(args) != 1 || len(args[0]) > 16384 {
			return Ticket{}, nil, errors.New("登录入口无效。")
		}
		uri, err := url.Parse(args[0])
		if err != nil || uri.Scheme != "aevora-chatgpt" || uri.Host != "connect" || uri.Path != "" || uri.Fragment != "" {
			return Ticket{}, nil, errors.New("登录入口无效。")
		}
		q, err := url.ParseQuery(uri.RawQuery)
		if err != nil || len(q) != 1 || len(q["ticket"]) != 1 {
			return Ticket{}, nil, errors.New("登录入口无效。")
		}
		raw, err = b64.DecodeString(q.Get("ticket"))
		if err != nil {
			return Ticket{}, nil, errors.New("登录入口无效。")
		}
	} else if overlayErr != nil {
		return Ticket{}, nil, overlayErr
	}
	var t Ticket
	if json.Unmarshal(raw, &t) != nil {
		return t, nil, errors.New("登录信息无效。")
	}
	return t, clean, validateTicket(t)
}

func randomText() string {
	data := make([]byte, 32)
	if _, err := rand.Read(data); err != nil {
		panic("secure random unavailable")
	}
	return b64.EncodeToString(data)
}

func hostID() (string, error) {
	root, err := platformStateDir()
	if err != nil {
		return "", errors.New("无法访问电脑上的 Aevora 设置目录。")
	}
	root = filepath.Join(root, "Aevora", "Login")
	if os.MkdirAll(root, 0700) != nil {
		return "", errors.New("无法保存 Aevora 登录设置。")
	}
	path := filepath.Join(root, "host-id")
	if data, e := os.ReadFile(path); e == nil && strings.HasPrefix(string(data), "urn:uuid:") && len(data) == 45 {
		return string(data), nil
	}
	id := make([]byte, 16)
	if _, err = rand.Read(id); err != nil {
		return "", err
	}
	id[6] = id[6]&15 | 64
	id[8] = id[8]&63 | 128
	value := fmt.Sprintf("urn:uuid:%x-%x-%x-%x-%x", id[:4], id[4:6], id[6:8], id[8:10], id[10:])
	// Exclusive creation prevents parallel launches assigning two identities.
	file, e := os.OpenFile(path, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0600)
	if os.IsExist(e) {
		data, e := os.ReadFile(path)
		return string(data), e
	}
	if e != nil {
		return "", e
	}
	defer file.Close()
	_, err = file.WriteString(value)
	return value, err
}

type authFailure struct{ Code, Message string }

func (e *authFailure) Error() string { return e.Message }
func safeProviderFailure(status int, raw []byte) error {
	var data map[string]any
	_ = json.Unmarshal(raw, &data)
	code, _ := data["error"].(string)
	if detail, ok := data["error"].(map[string]any); ok {
		code, _ = detail["code"].(string)
		if code == "" {
			code, _ = detail["type"].(string)
		}
	}
	switch code {
	case "subscription_sharing_user_not_eligible":
		return &authFailure{"account_not_eligible", "此账号或工作区暂不具备订阅接入资格。"}
	case "subscription_sharing_usage_limit_exceeded":
		return &authFailure{"usage_limit", "ChatGPT 订阅或本应用额度已达上限，请在 ChatGPT 用量设置中查看。"}
	case "invalid_grant":
		return &authFailure{"authorization_expired", "授权已过期或被使用，请重新登录。"}
	case "invalid_client":
		return &authFailure{"app_registration_failed", "应用注册未被接受，请联系维护者检查。"}
	}
	if status == 429 {
		return &authFailure{"usage_limit", "ChatGPT 额度或请求频率受限，请稍后重试。"}
	}
	if status == 401 || status == 403 {
		return &authFailure{"authorization_rejected", "OpenAI 未接受这次授权，请检查账号、工作区权限或服务地区。"}
	}
	return &authFailure{"provider_unavailable", "OpenAI 授权服务暂不可用，请稍后重试。"}
}

func jsonRequest(ctx context.Context, method, endpoint string, body []byte, contentType, capability string) (map[string]any, error) {
	request, err := http.NewRequestWithContext(ctx, method, endpoint, bytes.NewReader(body))
	if err != nil {
		return nil, errors.New("连接地址无效。")
	}
	request.Header.Set("Accept", "application/json")
	if contentType != "" {
		request.Header.Set("Content-Type", contentType)
	}
	if capability != "" {
		request.Header.Set("Authorization", "Aevora-Login "+capability)
	}
	response, err := httpClient.Do(request)
	if err != nil {
		return nil, &authFailure{"network_error", "网络连接未完成，请检查网络或代理后重试。"}
	}
	defer response.Body.Close()
	raw, err := io.ReadAll(io.LimitReader(response.Body, maxBody+1))
	if err != nil || len(raw) > maxBody {
		return nil, errors.New("服务返回的数据无效。")
	}
	if response.StatusCode < 200 || response.StatusCode >= 300 {
		if request.URL.Host == "auth.openai.com" {
			return nil, safeProviderFailure(response.StatusCode, raw)
		}
		return nil, errors.New("授权或账号交接未完成，请回到 Aevora 查看结果后重试。")
	}
	var result map[string]any
	if json.Unmarshal(raw, &result) != nil || result == nil {
		return nil, errors.New("服务返回的数据无效。")
	}
	return result, nil
}

func verifyIdentity(ctx context.Context, token, clientID, nonce string) (map[string]any, error) {
	invalid := errors.New("无法验证 OpenAI 返回的账号身份，请重新登录。")
	parts := strings.Split(token, ".")
	if len(parts) != 3 {
		return nil, invalid
	}
	headerRaw, err := b64.DecodeString(parts[0])
	if err != nil {
		return nil, invalid
	}
	var header map[string]any
	if json.Unmarshal(headerRaw, &header) != nil || header["alg"] != "RS256" {
		return nil, invalid
	}
	kid, ok := header["kid"].(string)
	if !ok || kid == "" {
		return nil, invalid
	}
	keys, err := jsonRequest(ctx, "GET", issuer+"/.well-known/jwks.json", nil, "", "")
	if err != nil {
		return nil, err
	}
	array, ok := keys["keys"].([]any)
	if !ok {
		return nil, invalid
	}
	var publicKey *rsa.PublicKey
	for _, entry := range array {
		key, ok := entry.(map[string]any)
		if !ok || key["kid"] != kid || key["kty"] != "RSA" {
			continue
		}
		ns, _ := key["n"].(string)
		es, _ := key["e"].(string)
		n, e1 := b64.DecodeString(ns)
		e, e2 := b64.DecodeString(es)
		exponent := new(big.Int).SetBytes(e)
		modulus := new(big.Int).SetBytes(n)
		if e1 != nil || e2 != nil || !exponent.IsInt64() || exponent.Int64() < 3 || exponent.Int64() > 2147483647 || modulus.BitLen() < 2048 {
			return nil, invalid
		}
		publicKey = &rsa.PublicKey{N: modulus, E: int(exponent.Int64())}
		break
	}
	if publicKey == nil {
		return nil, invalid
	}
	signature, err := b64.DecodeString(parts[2])
	if err != nil {
		return nil, invalid
	}
	digest := sha256.Sum256([]byte(parts[0] + "." + parts[1]))
	if rsa.VerifyPKCS1v15(publicKey, crypto.SHA256, digest[:], signature) != nil {
		return nil, invalid
	}
	payload, err := b64.DecodeString(parts[1])
	if err != nil {
		return nil, invalid
	}
	var claims map[string]any
	if json.Unmarshal(payload, &claims) != nil {
		return nil, invalid
	}
	audience := claims["aud"] == clientID
	if values, ok := claims["aud"].([]any); ok {
		for _, v := range values {
			if v == clientID {
				audience = true
			}
		}
	}
	exp, okExp := claims["exp"].(float64)
	iat, okIat := claims["iat"].(float64)
	sub, okSub := claims["sub"].(string)
	now := float64(time.Now().Unix())
	if claims["iss"] != issuer || !audience || !okSub || sub == "" || !okExp || !okIat || exp < now-30 || iat > now+30 || claims["nonce"] != nonce {
		return nil, invalid
	}
	return claims, nil
}

func pendingRegistration(t Ticket, save string) string {
	root, err := platformStateDir()
	if err != nil {
		return ""
	}
	root = filepath.Join(root, "Aevora", "Login")
	path := filepath.Join(root, "pending-registration.json")
	if save != "" {
		if os.MkdirAll(root, 0700) != nil {
			return ""
		}
		raw, _ := json.Marshal(map[string]string{"origin": t.Origin, "client_id": save})
		_ = os.WriteFile(path, raw, 0600)
		return save
	}
	raw, err := os.ReadFile(path)
	if err != nil {
		return ""
	}
	var record map[string]string
	if json.Unmarshal(raw, &record) == nil && record["origin"] == t.Origin && clientIDPattern.MatchString(record["client_id"]) && record["client_id"] != "dynamic_agent_client" {
		return record["client_id"]
	}
	return ""
}
func clearPendingRegistration() {
	root, err := platformStateDir()
	if err == nil {
		_ = os.Remove(filepath.Join(root, "Aevora", "Login", "pending-registration.json"))
	}
}

func finishOAuth(ctx context.Context, t Ticket, q url.Values, redirect, state, verifier, nonce string) (map[string]any, error) {
	if subtle.ConstantTimeCompare([]byte(q.Get("state")), []byte(state)) != 1 {
		return nil, errors.New("授权状态不匹配，请重新登录。")
	}
	if q.Get("error") != "" {
		return nil, errors.New("你取消了官网授权，账号没有连接。")
	}
	clientID := q.Get("client_id")
	if clientID == "" {
		clientID = t.ClientID
	}
	if !clientIDPattern.MatchString(clientID) || clientID == "dynamic_agent_client" || (t.ClientID != "" && clientID != t.ClientID) || q.Get("code") == "" {
		return nil, errors.New("官网未返回有效的应用授权。")
	}
	pendingRegistration(t, clientID)
	form := url.Values{"grant_type": {"authorization_code"}, "client_id": {clientID}, "code": {q.Get("code")}, "code_verifier": {verifier}, "redirect_uri": {redirect}, "resource": {resource}}
	result, err := jsonRequest(ctx, "POST", issuer+"/api/accounts/oauth/token", []byte(form.Encode()), "application/x-www-form-urlencoded", "")
	if err != nil {
		return nil, err
	}
	token, ok := result["id_token"].(string)
	if !ok {
		return nil, errors.New("授权结果缺少账号身份。")
	}
	claims, err := verifyIdentity(ctx, token, clientID, nonce)
	if err != nil {
		return nil, err
	}
	if t.Subject != "" && claims["sub"] != t.Subject {
		return nil, errors.New("登录的账号与选择的账号不同，原账号保持不变。")
	}
	scopeText, _ := result["scope"].(string)
	granted := strings.Fields(scopeText)
	plan := false
	for _, scope := range granted {
		if scope == planScope {
			plan = true
		}
	}
	if !plan {
		return nil, &authFailure{"plan_not_authorized", "尚未允许 Aevora 使用订阅，请重新登录并授权。"}
	}
	access, okAccess := result["access_token"].(string)
	refresh, okRefresh := result["refresh_token"].(string)
	seconds, okSeconds := result["expires_in"].(float64)
	if !okAccess || access == "" || !okRefresh || refresh == "" || !okSeconds || seconds <= 0 {
		return nil, errors.New("官网未返回完整的授权结果。")
	}
	email, _ := claims["email"].(string)
	return map[string]any{"client_id": clientID, "subject": claims["sub"], "email": email, "id_token": token, "access_token": access, "refresh_token": refresh, "scopes": granted, "expires_at": float64(time.Now().Unix()) + seconds}, nil
}

func encryptRecord(t Ticket, record map[string]any) ([]byte, error) {
	key, err := ecdh.P256().GenerateKey(rand.Reader)
	if err != nil {
		return nil, err
	}
	raw, err := b64.DecodeString(t.PublicKey)
	if err != nil {
		return nil, err
	}
	peer, err := ecdh.P256().NewPublicKey(raw)
	if err != nil {
		return nil, err
	}
	shared, err := key.ECDH(peer)
	if err != nil {
		return nil, err
	}
	derived := sha256.Sum256(append(append(shared, []byte(keyContext)...), []byte(t.ID)...))
	block, err := aes.NewCipher(derived[:])
	if err != nil {
		return nil, err
	}
	gcm, err := cipher.NewGCM(block)
	if err != nil {
		return nil, err
	}
	nonce := make([]byte, gcm.NonceSize())
	if _, err = rand.Read(nonce); err != nil {
		return nil, err
	}
	plain, err := json.Marshal(record)
	if err != nil {
		return nil, err
	}
	encrypted := gcm.Seal(nil, nonce, plain, []byte(t.ID))
	return json.Marshal(map[string]string{"public_key": b64.EncodeToString(key.PublicKey().Bytes()), "nonce": b64.EncodeToString(nonce), "ciphertext": b64.EncodeToString(encrypted)})
}

func nativeEndpoint(t Ticket, action string) string {
	return t.Origin + "/api/daily/chatgpt/native/" + t.ID + "/" + action
}
func notifyFailure(t Ticket, code string) {
	body, _ := json.Marshal(map[string]string{"error": code})
	ctx, cancel := context.WithTimeout(context.Background(), 8*time.Second)
	defer cancel()
	_, _ = jsonRequest(ctx, "POST", nativeEndpoint(t, "complete"), body, "application/json", t.Capability)
}

func runLogin(t Ticket) error {
	if t.ClientID == "" && !t.NewAccount {
		t.ClientID = pendingRegistration(t, "")
	}

	ctx, cancel := context.WithDeadline(context.Background(), time.Unix(int64(t.ExpiresAt), 0))
	defer cancel()
	initial, err := jsonRequest(ctx, "GET", nativeEndpoint(t, "status"), nil, "", t.Capability)
	if err != nil {
		return err
	}
	if initial["state"] == "connected" {
		return nil
	}
	if initial["state"] != "waiting" && initial["state"] != "authorizing" {
		return errHandled
	}
	host, err := hostID()
	if err != nil {
		return errors.New("无法准备电脑上的登录设置。")
	}
	listener, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		return errors.New("无法打开本机授权接收窗口。")
	}
	defer listener.Close()
	redirect := "http://" + listener.Addr().String() + "/auth/callback"
	state, nonce, verifier, viewSecret := randomText(), randomText(), randomText(), randomText()
	challenge := sha256.Sum256([]byte(verifier))
	values := url.Values{"client_id": {t.ClientID}, "ext_agent_host_id": {host}, "response_type": {"code"}, "redirect_uri": {redirect}, "scope": {scopes}, "resource": {resource}, "state": {state}, "nonce": {nonce}, "code_challenge_method": {"S256"}, "code_challenge": {b64.EncodeToString(challenge[:])}}
	if t.ClientID == "" {
		values.Set("client_id", "dynamic_agent_client")
		values.Set("agent_name_hint", "Aevora")
	}
	callbacks := make(chan url.Values, 1)
	var once sync.Once
	var mu sync.Mutex
	message := "正在接收官网授权，请稍候。"
	terminal := false
	statusPath := "/result/" + viewSecret
	handler := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Host != listener.Addr().String() {
			http.Error(w, "Invalid host", 400)
			return
		}
		w.Header().Set("Cache-Control", "no-store")
		w.Header().Set("Referrer-Policy", "no-referrer")
		w.Header().Set("X-Content-Type-Options", "nosniff")
		if r.URL.Path == "/auth/callback" && r.Method == "GET" {
			q, e := url.ParseQuery(r.URL.RawQuery)
			valid := e == nil && len(r.URL.RawQuery) < 32768
			for _, v := range q {
				if len(v) != 1 {
					valid = false
				}
			}
			if !valid || subtle.ConstantTimeCompare([]byte(q.Get("state")), []byte(state)) != 1 {
				http.Error(w, "Invalid callback", 400)
				return
			}
			once.Do(func() { callbacks <- q })
			http.Redirect(w, r, statusPath, http.StatusSeeOther)
			return
		}
		if r.URL.Path != statusPath || r.Method != "GET" {
			http.NotFound(w, r)
			return
		}
		mu.Lock()
		msg, done := message, terminal
		mu.Unlock()
		w.Header().Set("Content-Type", "text/html; charset=utf-8")
		w.Header().Set("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
		refresh := ""
		if !done {
			refresh = `<meta http-equiv="refresh" content="2">`
		}
		fmt.Fprintf(w, `<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Aevora · ChatGPT 登录</title>%s<style>body{margin:0;min-height:100vh;display:grid;place-items:center;background:radial-gradient(ellipse at top,#f8f4ef,#eee9f4);color:#585367;font:16px/1.9 system-ui}main{max-width:460px;margin:24px;padding:38px;border:1px solid #fff9;border-radius:28px;background:#fff5}h1{font:36px Georgia,serif}small{color:#81788e}a{color:inherit}</style><main><h1>Aevora</h1><p>%s</p><small>账号由 Aevora 接管续期。登录程序不会保存账号令牌。</small></main></html>`, refresh, html.EscapeString(msg))
	})
	server := &http.Server{Handler: handler, ReadHeaderTimeout: 5 * time.Second, ReadTimeout: 10 * time.Second, WriteTimeout: 10 * time.Second, MaxHeaderBytes: 32768}
	go func() { _ = server.Serve(listener) }()
	defer server.Close()
	if err = openBrowser(issuer + "/api/accounts/authorize?" + values.Encode()); err != nil {
		notifyFailure(t, "browser_unavailable")
		return errors.New("无法打开浏览器，请设置默认浏览器后重新登录。")
	}
	ticker := time.NewTicker(3 * time.Second)
	defer ticker.Stop()
	var query url.Values
	waiting := true
	for waiting {
		select {
		case query = <-callbacks:
			waiting = false
		case <-ctx.Done():
			notifyFailure(t, "expired")
			return errHandled
		case <-ticker.C:
			status, e := jsonRequest(ctx, "GET", nativeEndpoint(t, "status"), nil, "", t.Capability)
			if e == nil {
				s, _ := status["state"].(string)
				if s == "cancelled" || s == "expired" || s == "failed" {
					return errHandled
				}
			}
		}
	}
	record, err := finishOAuth(ctx, t, query, redirect, state, verifier, nonce)
	if err == nil {
		var envelope []byte
		envelope, err = encryptRecord(t, record)
		if err == nil {
			// Retrying the exact envelope is safe: the server consumes the handoff once.
			for attempt := 0; attempt < 3; attempt++ {
				var result map[string]any
				result, err = jsonRequest(ctx, "POST", nativeEndpoint(t, "complete"), envelope, "application/json", t.Capability)
				if err == nil && result["connected"] == true {
					break
				}
				if err == nil {
					err = errors.New("账号交接尚未完成。")
				}
				select {
				case <-time.After(time.Second):
				case <-ctx.Done():
				}
			}
		}
	}
	if err != nil {
		code := "invalid_response"
		var failure *authFailure
		if errors.As(err, &failure) {
			code = failure.Code
		}
		if query.Get("error") != "" {
			code = "access_denied"
		}
		notifyFailure(t, code)
	}
	mu.Lock()
	terminal = true
	if err == nil {
		clearPendingRegistration()
		message = "ChatGPT 已连接。回到原来的 Aevora 页面即可选择模型，页面会自动更新。"
	} else {
		message = err.Error()
	}
	mu.Unlock()
	// Give the callback page time to show a terminal result, then remove the listener.
	select {
	case <-time.After(resultVisibility):
	case <-ctx.Done():
	}
	if err != nil {
		return errHandled
	}
	return nil
}

func main() {
	executable, err := os.Executable()
	if err != nil {
		showError("无法打开登录程序。")
		return
	}
	data, err := os.ReadFile(executable)
	if err != nil {
		showError("无法读取登录程序。")
		return
	}
	ticket, clean, err := readTicket(os.Args[1:], data)
	if err != nil {
		showError(err.Error())
		return
	}
	release, err := singleInstance(ticket.ID)
	if err != nil {
		showError(err.Error())
		return
	}
	defer release()
	if err = installProgram(clean); err != nil {
		showError("无法准备 Aevora 登录入口。请关闭已有登录程序后重试。")
		return
	}
	if err = runLogin(ticket); err != nil && !errors.Is(err, errHandled) {
		showError(err.Error())
	}
}
