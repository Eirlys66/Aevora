//go:build windows

package main

import (
	"bytes"
	"errors"
	"net/http"
	"net/netip"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"syscall"
	"unsafe"
)

func platformOpenBrowser(address string) error {
	return exec.Command("rundll32.exe", "url.dll,FileProtocolHandler", address).Start()
}
func showError(message string) {
	title, _ := syscall.UTF16PtrFromString("Aevora · ChatGPT 登录")
	text, _ := syscall.UTF16PtrFromString(message)
	syscall.NewLazyDLL("user32.dll").NewProc("MessageBoxW").Call(0, uintptr(unsafe.Pointer(text)), uintptr(unsafe.Pointer(title)), 0x40)
}
func singleInstance(id string) (func(), error) {
	name, _ := syscall.UTF16PtrFromString("Local\\AevoraChatGPTLoginV1-" + id)
	handle, _, err := syscall.NewLazyDLL("kernel32.dll").NewProc("CreateMutexW").Call(0, 0, uintptr(unsafe.Pointer(name)))
	if handle == 0 {
		return nil, errors.New("无法准备登录程序。")
	}
	if err == syscall.ERROR_ALREADY_EXISTS {
		syscall.CloseHandle(syscall.Handle(handle))
		return nil, errors.New("这次登录已经打开。若官网窗口已关闭，请在 Aevora 取消登录后重新开始。")
	}
	return func() { syscall.CloseHandle(syscall.Handle(handle)) }, nil
}
func installProgram(clean []byte) error {
	root, err := os.UserCacheDir()
	if err != nil {
		return err
	}
	root = filepath.Join(root, "Aevora", "Login")
	if err = os.MkdirAll(root, 0700); err != nil {
		return err
	}
	target := filepath.Join(root, "AevoraLogin.exe")
	current, _ := os.Executable()
	installed, _ := os.ReadFile(target)
	if !strings.EqualFold(current, target) && !bytes.Equal(installed, clean) {
		temporary := target + ".new"
		if err = os.WriteFile(temporary, clean, 0700); err != nil {
			return err
		}
		if err = os.Rename(temporary, target); err != nil {
			return err
		}
	}
	base := `HKCU\Software\Classes\aevora-chatgpt`
	for _, args := range [][]string{
		{"add", base, "/ve", "/d", "URL:Aevora ChatGPT Login", "/f"},
		{"add", base, "/v", "URL Protocol", "/d", "", "/f"},
		{"add", base + `\shell\open\command`, "/ve", "/d", `"` + target + `" "%1"`, "/f"},
	} {
		cmd := exec.Command("reg.exe", args...)
		cmd.SysProcAttr = &syscall.SysProcAttr{HideWindow: true}
		if err = cmd.Run(); err != nil {
			return err
		}
	}
	return nil
}

// Honor environment proxies first, then the user's static Windows system proxy.
// PAC-only and managed-proxy installations still need real-device acceptance.
func systemProxy(request *http.Request) (*url.URL, error) {
	if ip, err := netip.ParseAddr(request.URL.Hostname()); err == nil && (ip.IsLoopback() || netip.MustParsePrefix("100.64.0.0/10").Contains(ip)) {
		return nil, nil
	}
	if request.URL.Hostname() == "localhost" {
		return nil, nil
	}

	if proxy, err := http.ProxyFromEnvironment(request); proxy != nil || err != nil {
		return proxy, err
	}
	base := `HKCU\Software\Microsoft\Windows\CurrentVersion\Internet Settings`
	query := func(name string) string {
		cmd := exec.Command("reg.exe", "query", base, "/v", name)
		cmd.SysProcAttr = &syscall.SysProcAttr{HideWindow: true}
		raw, err := cmd.Output()
		if err != nil {
			return ""
		}
		for _, line := range strings.Split(string(raw), "\n") {
			parts := strings.Fields(line)
			if len(parts) >= 3 && parts[0] == name {
				return strings.Join(parts[2:], " ")
			}
		}
		return ""
	}
	if query("ProxyEnable") != "0x1" {
		return nil, nil
	}
	raw := query("ProxyServer")
	if strings.Contains(raw, "=") {
		selected := ""
		for _, part := range strings.Split(raw, ";") {
			k, v, ok := strings.Cut(part, "=")
			if ok && k == request.URL.Scheme {
				selected = v
			}
		}
		raw = selected
	}
	if raw == "" {
		return nil, nil
	}
	if !strings.Contains(raw, "://") {
		raw = "http://" + raw
	}
	return url.Parse(raw)
}

func platformStateDir() (string, error) { return os.UserCacheDir() }
