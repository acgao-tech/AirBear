package main

import (
	"bufio"
	"context"
	"crypto/ecdsa"
	"crypto/ed25519"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"slices"
	"testing"
	"time"
)

func signed(t *testing.T, c claims) (assertion, workerKey, ed25519.PrivateKey) {
	t.Helper()
	pub, private, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	b, err := json.Marshal(c)
	if err != nil {
		t.Fatal(err)
	}
	payload := base64.RawURLEncoding.EncodeToString(b)
	return assertion{Kid: "test", Payload: payload, Signature: base64.RawURLEncoding.EncodeToString(ed25519.Sign(private, []byte(payload)))}, workerKey{Kid: "test", PublicKey: base64.RawURLEncoding.EncodeToString(pub)}, private
}
func validClaims() claims {
	return claims{V: 1, Project: "airbear", Realm: "rlm_test", Role: "sponsored", Sponsor: "owner", Device: "phone", App: "airbear-ios", Addresses: []string{"127.0.0.1"}, Iat: time.Now().UnixMilli(), Exp: time.Now().Add(time.Hour).UnixMilli()}
}

func TestIdentityBoundaries(t *testing.T) {
	for _, scenario := range []string{"valid", "signature", "realm", "project", "expiry", "future", "address"} {
		t.Run(scenario, func(t *testing.T) {
			c := validClaims()
			expected := "rlm_test"
			address := "127.0.0.1"
			switch scenario {
			case "realm":
				expected = "rlm_other"
			case "project":
				c.Project = "excode"
			case "expiry":
				c.Exp = time.Now().Add(-2 * time.Minute).UnixMilli()
			case "future":
				c.Iat = time.Now().Add(2 * time.Minute).UnixMilli()
			case "address":
				address = "100.64.0.9"
			}
			a, key, _ := signed(t, c)
			if scenario == "signature" {
				a.Payload += "A"
			}
			_, err := verifyAssertion(a, []workerKey{key}, address, expected, time.Now())
			if (err == nil) != (scenario == "valid") {
				t.Fatalf("identity result: %v", err)
			}
		})
	}
}

func testService(t *testing.T) *service {
	return &service{dir: t.TempDir(), wake: make(chan struct{}, 1), connections: map[net.Conn]string{}, state: persisted{DeviceID: "receiver", Session: "session", RealmID: "rlm_test", Clients: map[string]string{}, PublicKeys: map[string]string{}}}
}

func TestSponsorshipKeepsOtherReceivers(t *testing.T) {
	s := testService(t)
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer session" || r.Header.Get("X-Cosmic-Bundle-ID") != receiverBundle {
			t.Error("missing session or app identity")
		}
		switch r.URL.Path {
		case "/remote/members":
			_, _ = io.WriteString(w, `{"members":[{"deviceID":"phone","hosts":["other-receiver"]}]}`)
		case "/remote/sponsorships":
			var body struct{ Hosts []string }
			if json.NewDecoder(r.Body).Decode(&body) != nil {
				t.Error("invalid request")
			}
			if !slices.Contains(body.Hosts, "receiver") || !slices.Contains(body.Hosts, "other-receiver") {
				t.Errorf("lost receiver permission: %v", body.Hosts)
			}
			_, _ = io.WriteString(w, `{"credentialID":"credential","realmID":"rlm_test"}`)
		default:
			t.Errorf("unexpected route %s", r.URL.Path)
			http.NotFound(w, r)
		}
	}))
	defer server.Close()
	s.api = &cosmicAPI{base: server.URL + "/", http: server.Client()}
	_, err := s.control(context.Background(), controlRequest{Action: "sponsor", Request: json.RawMessage(`{"deviceID":"phone","appID":"airbear-ios","label":"My Phone"}`)})
	if err != nil {
		t.Fatal(err)
	}
	if s.snapshot().Clients["phone"] != "My Phone" {
		t.Fatal("receiver did not save its approval")
	}
	info, err := os.Stat(filepath.Join(s.dir, "account.json"))
	if err != nil || info.Mode().Perm() != 0600 {
		t.Fatal("credentials must be private")
	}
}

func TestExpiredSignInCannotComplete(t *testing.T) {
	s := testService(t)
	s.pending = &attempt{State: "state", Expires: time.Now().Add(-time.Minute)}
	if _, err := s.control(context.Background(), controlRequest{Action: "complete", State: "state", Ticket: "ticket"}); err == nil {
		t.Fatal("expired attempt accepted")
	}
}

func TestExpiredSessionCanBeDisconnected(t *testing.T) {
	s := testService(t)
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(401)
		_, _ = io.WriteString(w, `{"error":"Not authenticated"}`)
	}))
	defer server.Close()
	s.api = &cosmicAPI{base: server.URL + "/", http: server.Client()}
	if _, err := s.control(context.Background(), controlRequest{Action: "disconnect"}); err != nil {
		t.Fatal(err)
	}
	if s.snapshot().Session != "" || s.snapshot().RealmID != "" {
		t.Fatal("expired session prevented a new sign-in")
	}
}

func TestBrowserSignInVerifier(t *testing.T) {
	s := testService(t)
	s.state.Session = ""
	s.state.RealmID = ""
	var verifierHash string
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body map[string]string
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			t.Error(err)
		}
		switch r.URL.Path {
		case "/devices/check-in":
			_, _ = io.WriteString(w, `{}`)
		case "/auth/apple/start":
			verifierHash = body["verifierHash"]
			if raw, e := base64.RawURLEncoding.DecodeString(verifierHash); e != nil || len(raw) != 32 {
				t.Error("verifier hash must be base64url SHA-256")
			}
			u := url.URL{Scheme: "https", Host: "appleid.apple.com", Path: "/auth/authorize"}
			u.RawQuery = url.Values{"state": {body["state"]}, "nonce": {body["nonceHash"]}, "client_id": {"com.acgao.AirTrafficControl.siwa"}, "redirect_uri": {s.api.base + "auth/apple/callback"}}.Encode()
			_ = json.NewEncoder(w).Encode(map[string]string{"authorizationURL": u.String()})
		case "/auth/apple/complete":
			h := sha256.Sum256([]byte(body["verifier"]))
			if base64.RawURLEncoding.EncodeToString(h[:]) != verifierHash {
				t.Error("verifier does not match the stored hash")
			}
			_, _ = io.WriteString(w, `{}`)
		default:
			t.Error("unexpected sign-in route")
		}
	}))
	defer server.Close()
	s.api = &cosmicAPI{base: server.URL + "/", http: server.Client()}
	if _, err := s.control(context.Background(), controlRequest{Action: "start"}); err != nil {
		t.Fatal(err)
	}
	if _, err := s.control(context.Background(), controlRequest{Action: "complete", State: s.pending.State, Ticket: "ticket"}); err != nil {
		t.Fatal(err)
	}
	if s.snapshot().Session == "" || s.pending != nil {
		t.Fatal("receiver sign-in did not persist or consume the attempt")
	}
}

func TestGatewayApprovalAndForwarding(t *testing.T) {
	for _, scenario := range []string{"approved", "unapproved", "wrong-project", "wrong-receiver-port", "replaced-device-key"} {
		t.Run(scenario, func(t *testing.T) {
			s := testService(t)
			deviceKey, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
			if err != nil {
				t.Fatal(err)
			}
			s.state.PublicKeys["phone"] = base64.RawURLEncoding.EncodeToString(elliptic.Marshal(elliptic.P256(), deviceKey.X, deviceKey.Y))
			if scenario == "replaced-device-key" {
				deviceKey, err = ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
				if err != nil {
					t.Fatal(err)
				}
			}
			clientClaims := validClaims()
			if scenario == "wrong-project" {
				clientClaims.Project = "showshark"
			}
			client, key, private := signed(t, clientClaims)
			serverClaims := validClaims()
			serverClaims.Device = "receiver"
			serverClaims.Role = "owner"
			serverClaims.App = "airbear-receiver"
			b, _ := json.Marshal(serverClaims)
			payload := base64.RawURLEncoding.EncodeToString(b)
			s.proof = cachedProof{Identity: assertion{Kid: "test", Payload: payload, Signature: base64.RawURLEncoding.EncodeToString(ed25519.Sign(private, []byte(payload)))}, Claims: serverClaims, Keys: []workerKey{key}, Fetched: time.Now()}
			if scenario != "unapproved" {
				s.state.Clients["phone"] = "Phone"
			}
			dialed := make(chan string, 1)
			s.dialContext = func(_ context.Context, _ string, address string) (net.Conn, error) {
				dialed <- address
				local, feed := net.Pipe()
				go func() {
					defer feed.Close()
					b := make([]byte, 4)
					_, _ = io.ReadFull(feed, b)
					_, _ = feed.Write(append([]byte("feed:"), b...))
				}()
				return local, nil
			}
			listener, err := net.Listen("tcp", "127.0.0.1:0")
			if err != nil {
				t.Fatal(err)
			}
			defer listener.Close()
			done := make(chan struct{})
			go func() {
				defer close(done)
				conn, e := listener.Accept()
				if e == nil {
					s.gateway(context.Background(), conn, s.snapshot())
				}
			}()
			conn, err := net.Dial("tcp", listener.Addr().String())
			if err != nil {
				t.Fatal(err)
			}
			defer conn.Close()
			_ = conn.SetDeadline(time.Now().Add(3 * time.Second))
			_, err = exchangeIdentity(conn, client)
			if err != nil {
				t.Fatal(err)
			}
			port := 30047
			if scenario == "wrong-receiver-port" {
				port = 22
			}
			reader := bufio.NewReader(conn)
			if scenario != "unapproved" && scenario != "wrong-project" {
				line, e := reader.ReadBytes('\n')
				if e != nil {
					t.Fatal(e)
				}
				var challenge struct {
					Challenge string `json:"challenge"`
				}
				if json.Unmarshal(line, &challenge) != nil {
					t.Fatal("invalid challenge")
				}
				hash := sha256.Sum256([]byte(streamSigningString("rlm_test", "receiver", challenge.Challenge, port)))
				r, s, err := ecdsa.Sign(rand.Reader, deviceKey, hash[:])
				if err != nil {
					t.Fatal(err)
				}
				signature := make([]byte, 64)
				r.FillBytes(signature[:32])
				s.FillBytes(signature[32:])
				_ = json.NewEncoder(conn).Encode(map[string]any{"port": port, "signature": base64.RawURLEncoding.EncodeToString(signature)})
			}
			line, e := reader.ReadString('\n')
			if scenario != "approved" {
				if e == nil {
					t.Fatalf("unauthorized gateway request answered %s", line)
				}
				select {
				case address := <-dialed:
					t.Fatalf("unauthorized access forwarded to %s", address)
				default:
				}
			} else {
				if e != nil || line != "{\"ok\":true}\n" {
					t.Fatalf("gateway reply: %s %v", line, e)
				}
				_, _ = io.WriteString(conn, "data")
				data := make([]byte, 9)
				_, e = io.ReadFull(reader, data)
				if e != nil || string(data) != "feed:data" {
					t.Fatalf("feed was not preserved: %q %v", data, e)
				}
				if address := <-dialed; address != "127.0.0.1:30047" {
					t.Fatal(address)
				}
			}
			_ = conn.Close()
			select {
			case <-done:
			case <-time.After(3 * time.Second):
				t.Fatal("gateway did not close")
			}
		})
	}
}

func TestReceiverRevocationClosesActiveConnections(t *testing.T) {
	s := testService(t)
	a, b := net.Pipe()
	defer a.Close()
	defer b.Close()
	s.state.Clients["phone"] = "Phone"
	s.state.Clients["other"] = "Other"
	s.connections[a] = "phone"
	if _, err := s.control(context.Background(), controlRequest{Action: "revoke", DeviceID: "phone"}); err != nil {
		t.Fatal(err)
	}
	if _, ok := s.snapshot().Clients["phone"]; ok {
		t.Fatal("approval remained")
	}
	if s.snapshot().Clients["other"] != "Other" {
		t.Fatal("another approval changed")
	}
	_ = b.SetReadDeadline(time.Now().Add(time.Second))
	var data [1]byte
	if _, err := b.Read(data[:]); err != io.EOF {
		t.Fatalf("active connection survived revocation: %v", err)
	}
}

func TestStatusCheckSchedule(t *testing.T) {
	low, mid, high := func() float64 { return 0 }, func() float64 { return 0.5 }, func() float64 { return 1 }
	// An answer: the usual interval, a tenth either side.
	if got := afterStatus(nil, 0, mid); got != statusInterval {
		t.Fatalf("after an answer: %v", got)
	}
	if lo, hi := afterStatus(nil, 0, low), afterStatus(nil, 0, high); lo != statusInterval*9/10 || hi != statusInterval*11/10 {
		t.Fatalf("jitter: %v to %v", lo, hi)
	}
	// Failures in a row double the wait, to an hour at most.
	unreachable := fmt.Errorf("Cosmic could not be reached")
	for failures, want := range map[int]time.Duration{1: statusInterval, 2: 2 * statusInterval, 3: statusIntervalMax, 9: statusIntervalMax} {
		if got := afterStatus(unreachable, failures, mid); got != want {
			t.Fatalf("after %d failures: %v, want %v", failures, got, want)
		}
	}
	// Cosmic's Retry-After is honoured when it asks for longer, within reason, and never shortens the wait.
	if got := afterStatus(&apiError{Status: 429, RetryAfter: 2 * time.Hour}, 1, mid); got != 2*time.Hour {
		t.Fatalf("Retry-After: %v", got)
	}
	if got := afterStatus(&apiError{Status: 429, RetryAfter: 48 * time.Hour}, 1, mid); got != 6*time.Hour {
		t.Fatalf("Retry-After cap: %v", got)
	}
	if got := afterStatus(&apiError{Status: 429, RetryAfter: time.Second}, 1, mid); got != statusInterval {
		t.Fatalf("short Retry-After: %v", got)
	}
	// Nothing asks Cosmic more often than the local check runs.
	if statusInterval < 10*localCheckInterval {
		t.Fatalf("status interval %v is too close to the local check", statusInterval)
	}
}

func TestRetryAfterIsRead(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Retry-After", "120")
		w.WriteHeader(http.StatusTooManyRequests)
		_, _ = w.Write([]byte(`{"error":"Too many requests"}`))
	}))
	defer server.Close()
	api := &cosmicAPI{base: server.URL + "/", http: server.Client()}
	var failure *apiError
	if err := api.call(context.Background(), "GET", "remote/status", "token", nil, nil); !errors.As(err, &failure) || failure.Status != 429 || failure.RetryAfter != 2*time.Minute {
		t.Fatalf("got %#v", err)
	}
}
