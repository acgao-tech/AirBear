package main

import (
	"bufio"
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
	"time"

	"tailscale.com/tsnet"
)

type deviceTransport struct {
	key        *ecdsa.PrivateKey
	credential string
}

func (d *deviceTransport) RoundTrip(r *http.Request) (*http.Response, error) {
	r.Header.Set("X-Cosmic-Bundle-ID", "com.acgao.AirTrafficControl")
	if d.credential != "" {
		var body []byte
		if r.GetBody != nil {
			b, err := r.GetBody()
			if err != nil {
				return nil, err
			}
			body, _ = io.ReadAll(b)
			_ = b.Close()
		}
		timestamp := strconv.FormatInt(time.Now().UnixMilli(), 10)
		nonce := randomToken()
		path := r.URL.EscapedPath()
		if r.URL.RawQuery != "" {
			path += "?" + r.URL.RawQuery
		}
		message := strings.Join([]string{"cosmic-remote-device-v1", "airbear", r.Method, path, timestamp, nonce, digest(string(body))}, "\n")
		r.Header.Set("X-Remote-Credential", d.credential)
		r.Header.Set("X-Remote-Timestamp", timestamp)
		r.Header.Set("X-Remote-Nonce", nonce)
		r.Header.Set("X-Remote-Signature", deviceSignature(d.key, message))
	}
	return http.DefaultTransport.RoundTrip(r)
}
func deviceSignature(key *ecdsa.PrivateKey, message string) string {
	h := sha256.Sum256([]byte(message))
	r, s, err := ecdsa.Sign(rand.Reader, key, h[:])
	if err != nil {
		panic(err)
	}
	b := make([]byte, 64)
	r.FillBytes(b[:32])
	s.FillBytes(b[32:])
	return base64.RawURLEncoding.EncodeToString(b)
}

// The fixture is an isolated, short-lived staging account, never a user's account.
// The test removes its project membership through the normal account API when it ends.
func TestStagingRemoteAccess(t *testing.T) {
	path := os.Getenv("AIRBEAR_REMOTE_STAGING_FIXTURE")
	if path == "" {
		t.Skip("set AIRBEAR_REMOTE_STAGING_FIXTURE for the live staging test")
	}
	var fixture struct {
		Session  string `json:"session"`
		DeviceID string `json:"deviceID"`
	}
	b, err := os.ReadFile(path)
	if err != nil || json.Unmarshal(b, &fixture) != nil || fixture.Session == "" {
		t.Fatal("invalid staging fixture")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 150*time.Second)
	defer cancel()
	s := testService(t)
	s.api = newAPI(true)
	s.state.DeviceID = fixture.DeviceID
	s.state.Session = fixture.Session
	s.state.RealmID = ""
	defer func() {
		cleanup, cancel := context.WithTimeout(context.Background(), 20*time.Second)
		defer cancel()
		if err := s.api.call(cleanup, "DELETE", "account", fixture.Session, nil, nil); err != nil {
			t.Errorf("staging account cleanup: %v", err)
		}
	}()
	s.dialContext = func(context.Context, string, string) (net.Conn, error) {
		a, b := net.Pipe()
		go func() { defer b.Close(); _, _ = io.WriteString(b, "AirBear staging feed\n") }()
		return a, nil
	}
	done := make(chan struct{})
	go func() { defer close(done); s.run(ctx) }()
	defer func() {
		cancel()
		select {
		case <-done:
		case <-time.After(10 * time.Second):
			t.Error("receiver did not stop")
		}
	}()
	for {
		s.mu.Lock()
		status := s.status
		s.mu.Unlock()
		if status == "Connected" {
			break
		}
		select {
		case <-done:
			t.Fatalf("receiver stopped before connecting: %s", status)
		case <-ctx.Done():
			t.Fatalf("receiver did not connect: %s", status)
		case <-time.After(time.Second):
		}
	}
	p := s.snapshot()
	clientID := randomToken()
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	transport := &deviceTransport{key: key}
	api := newAPI(true)
	api.http.Transport = transport
	if err := api.checkin(ctx, clientID, ""); err != nil {
		t.Fatal(err)
	}
	publicKey := base64.RawURLEncoding.EncodeToString(elliptic.Marshal(elliptic.P256(), key.X, key.Y))
	timestamp := time.Now().UnixMilli()
	request, _ := json.Marshal(map[string]any{"deviceID": clientID, "appID": "airbear-ios", "label": "AirBear staging client", "publicKey": publicKey, "protection": "keychain", "timestamp": timestamp,
		"possession": deviceSignature(key, strings.Join([]string{"cosmic-remote-possession-v1", "airbear", clientID, publicKey, strconv.FormatInt(timestamp, 10)}, "\n"))})
	answer, err := s.control(ctx, controlRequest{Action: "sponsor", Request: request})
	if err != nil {
		t.Fatal(err)
	}
	transport.credential = answer.(map[string]any)["credentialID"].(string)
	joined, err := api.join(ctx, clientID, "")
	if err != nil {
		t.Fatal(err)
	}
	client := &tsnet.Server{Dir: filepath.Join(t.TempDir(), "client"), Hostname: joined.NodeName, ControlURL: joined.ControlURL, AuthKey: joined.AuthKey, Logf: func(string, ...any) {}}
	defer client.Close()
	if _, err := client.Up(ctx); err != nil {
		t.Fatal(err)
	}
	defer func() {
		cleanup, cancel := context.WithTimeout(context.Background(), 20*time.Second)
		defer cancel()
		_ = api.call(cleanup, "POST", "remote/leave", "", map[string]any{"deviceID": clientID, "realmID": p.RealmID}, nil)
	}()
	var mine assertion
	var host cachedProof
	for {
		err = api.call(ctx, "GET", "remote/identity?realm="+p.RealmID, "", nil, &mine)
		if err == nil {
			host, err = s.proofFor(ctx, p)
		}
		if err == nil {
			break
		}
		select {
		case <-ctx.Done():
			t.Fatalf("nodes were not registered: %v", err)
		case <-time.After(2 * time.Second):
		}
	}
	if len(host.Claims.Addresses) == 0 {
		t.Fatal("receiver has no addresses")
	}
	conn, err := client.Dial(ctx, "tcp", net.JoinHostPort(host.Claims.Addresses[0], "30101"))
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	_ = conn.SetDeadline(time.Now().Add(20 * time.Second))
	identity, err := exchangeIdentity(conn, mine)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := verifyAssertion(identity, host.Keys, host.Claims.Addresses[0], p.RealmID, time.Now()); err != nil {
		t.Fatal(err)
	}
	reader := bufio.NewReader(conn)
	line, err := reader.ReadBytes('\n')
	if err != nil {
		t.Fatal(err)
	}
	var challenge struct {
		Challenge string `json:"challenge"`
	}
	if json.Unmarshal(line, &challenge) != nil {
		t.Fatal("invalid gateway challenge")
	}
	if err := json.NewEncoder(conn).Encode(map[string]any{"port": 30047, "signature": deviceSignature(key, streamSigningString(p.RealmID, p.DeviceID, challenge.Challenge, 30047))}); err != nil {
		t.Fatal(err)
	}
	line, err = reader.ReadBytes('\n')
	if err != nil || string(line) != "{\"ok\":true}\n" {
		t.Fatalf("gateway refused: %q %v", line, err)
	}
	line, err = reader.ReadBytes('\n')
	if err != nil || string(line) != "AirBear staging feed\n" {
		t.Fatalf("incorrect feed: %q %v", line, err)
	}
	fmt.Println("PASS: two real staging nodes, sponsored client, signed identities, approved key, receiver feed")
}
