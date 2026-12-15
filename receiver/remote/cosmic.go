package main

import (
	"bytes"
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"time"
)

const receiverBundle = "com.acgao.airbear.receiver"
const callbackScheme = "airbear-receiver-auth"

type cosmicAPI struct {
	base string
	http *http.Client
}

type apiError struct {
	Status int
	Code   string
	// RetryAfter is how long Cosmic asked the caller to wait (its Retry-After header, in seconds), or zero.
	RetryAfter time.Duration
}

func (e *apiError) Error() string { return fmt.Sprintf("Cosmic: %s (HTTP %d)", e.Code, e.Status) }

func newAPI(staging bool) *cosmicAPI {
	host := "cosmic-api.acgao.com"
	if staging {
		host = "cosmic-api-staging.acgao.com"
	}
	return &cosmicAPI{base: "https://" + host + "/airbear/v1/", http: &http.Client{
		Timeout:       20 * time.Second,
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}}
}

// Every response is bounded. Error bodies and credentials never enter the log.
func (a *cosmicAPI) call(ctx context.Context, method, path, token string, body, out any) error {
	var data []byte
	var err error
	if body != nil {
		data, err = json.Marshal(body)
		if err != nil {
			return err
		}
	}
	req, err := http.NewRequestWithContext(ctx, method, a.base+path, bytes.NewReader(data))
	if err != nil {
		return err
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("User-Agent", "AirBearReceiver/"+version)
	req.Header.Set("X-Cosmic-Bundle-ID", receiverBundle)
	req.Header.Set("X-Cosmic-App-Version", version)
	req.Header.Set("X-Cosmic-Build", "1")
	req.Header.Set("X-Cosmic-Platform", "linux")
	req.Header.Set("X-Cosmic-Channel", "linux-package")
	if token != "" {
		req.Header.Set("Authorization", "Bearer "+token)
	}
	resp, err := a.http.Do(req)
	if err != nil {
		return fmt.Errorf("Cosmic could not be reached")
	}
	defer resp.Body.Close()
	b, err := io.ReadAll(io.LimitReader(resp.Body, 1<<20+1))
	if err != nil || len(b) > 1<<20 {
		return fmt.Errorf("Cosmic response is too large or incomplete")
	}
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		var failure struct {
			Error string `json:"error"`
		}
		_ = json.Unmarshal(b, &failure)
		if len(failure.Error) > 80 {
			failure.Error = "request refused"
		}
		retryAfter := time.Duration(0)
		if seconds, e := strconv.Atoi(strings.TrimSpace(resp.Header.Get("Retry-After"))); e == nil && seconds > 0 {
			retryAfter = time.Duration(seconds) * time.Second
		}
		return &apiError{resp.StatusCode, failure.Error, retryAfter}
	}
	if out == nil {
		return nil
	}
	return json.Unmarshal(b, out)
}

func randomToken() string {
	b := make([]byte, 32)
	if _, err := rand.Read(b); err != nil {
		panic(err)
	}
	return base64.RawURLEncoding.EncodeToString(b)
}
func digest(s string) string { h := sha256.Sum256([]byte(s)); return hex.EncodeToString(h[:]) }

func (a *cosmicAPI) checkin(ctx context.Context, id, token string) error {
	var result struct {
		Session string `json:"session"`
	}
	return a.call(ctx, "POST", "devices/check-in", token, map[string]any{
		"deviceID": id, "model": "AirBear Raspberry Pi", "osVersion": "Linux", "locale": "en_US",
	}, &result)
}

type joinResult struct {
	JoinID     string `json:"joinID"`
	AuthKey    string `json:"authKey"`
	ControlURL string `json:"controlURL"`
	RealmID    string `json:"realmID"`
	NodeName   string `json:"nodeName"`
}

func (a *cosmicAPI) join(ctx context.Context, id, token string) (joinResult, error) {
	var result joinResult
	if err := a.call(ctx, "POST", "remote/join", token, map[string]any{"deviceID": id, "appRef": id}, &result); err != nil {
		return result, err
	}
	for n := 0; n < 35; n++ {
		select {
		case <-ctx.Done():
			return result, ctx.Err()
		case <-time.After(time.Second):
		}
		var next joinResult
		if err := a.call(ctx, "GET", "remote/join/"+url.PathEscape(result.JoinID), token, nil, &next); err != nil {
			return result, err
		}
		if next.AuthKey != "" {
			control, err := url.Parse(next.ControlURL)
			expected := "remote.acgao.com"
			if strings.Contains(a.base, "-staging.") {
				expected = "remote-staging.acgao.com"
			}
			if err != nil || control.Scheme != "https" || control.Host != expected || control.User != nil {
				return result, fmt.Errorf("Unexpected Headscale service")
			}
			return next, nil
		}
	}
	return result, fmt.Errorf("Headscale enrollment timed out")
}
