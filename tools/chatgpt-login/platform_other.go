//go:build !windows

package main

import (
	"fmt"
	"net/http"
	"net/url"
	"os"
	"os/exec"
)

func platformOpenBrowser(address string) error            { return exec.Command("xdg-open", address).Start() }
func showError(message string)                            { fmt.Println(message) }
func singleInstance(string) (func(), error)               { return func() {}, nil }
func installProgram([]byte) error                         { return nil }
func systemProxy(request *http.Request) (*url.URL, error) { return http.ProxyFromEnvironment(request) }

func platformStateDir() (string, error) { return os.UserConfigDir() }
