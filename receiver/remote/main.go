// airbear-remote owns the receiver's Cosmic session and its userspace Headscale node.
// Its control socket is available only to the airbear user. airbear-admin checks admin
// authorization before forwarding a request. No system routes or VPN settings change.
package main

import (
	"context"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"log"
	"math/rand"
	"net"
	"net/url"
	"os"
	"os/signal"
	"path/filepath"
	"strings"
	"sync"
	"syscall"
	"time"

	"tailscale.com/tsnet"
)

var version = "1.13.0"

type persisted struct {
	DeviceID   string            `json:"deviceID"`
	Session    string            `json:"session,omitempty"`
	RealmID    string            `json:"realmID,omitempty"`
	NodeName   string            `json:"nodeName,omitempty"`
	ControlURL string            `json:"controlURL,omitempty"`
	Clients    map[string]string `json:"clients"`    // device -> label; receiver-specific approval
	PublicKeys map[string]string `json:"publicKeys"` // approved device keys; an ID alone proves nothing
}

// Existing account files encode enrollment in the session and realm fields.
type accountPhase uint8

const (
	signedOut accountPhase = iota
	awaitingRealm
	enrolled
)

func (p persisted) phase() accountPhase {
	if p.Session == "" {
		return signedOut
	}
	if p.RealmID == "" {
		return awaitingRealm
	}
	return enrolled
}

type attempt struct {
	State, Verifier, Token string
	Expires                time.Time
}
type service struct {
	mu          sync.Mutex
	operations  sync.Mutex
	api         *cosmicAPI
	dir         string
	state       persisted
	pending     *attempt
	status      string
	wake        chan struct{}
	connections map[net.Conn]string
	proofMu     sync.Mutex
	proof       cachedProof
	dialContext func(context.Context, string, string) (net.Conn, error)
}

func (s *service) saveLocked() error {
	b, err := json.Marshal(s.state)
	if err != nil {
		return err
	}
	p := filepath.Join(s.dir, "account.json")
	if err = os.WriteFile(p+".tmp", b, 0600); err != nil {
		return err
	}
	return os.Rename(p+".tmp", p)
}
func (s *service) notify() {
	select {
	case s.wake <- struct{}{}:
	default:
	}
}
func (s *service) snapshot() persisted {
	s.mu.Lock()
	defer s.mu.Unlock()
	p := s.state
	p.Clients = make(map[string]string, len(s.state.Clients))
	p.PublicKeys = make(map[string]string, len(s.state.PublicKeys))
	for k, v := range s.state.Clients {
		p.Clients[k] = v
	}
	for k, v := range s.state.PublicKeys {
		p.PublicKeys[k] = v
	}
	return p
}

type controlRequest struct {
	Action   string          `json:"action"`
	State    string          `json:"state"`
	Ticket   string          `json:"ticket"`
	DeviceID string          `json:"deviceID"`
	Request  json.RawMessage `json:"request"`
}

func (s *service) control(ctx context.Context, r controlRequest) (any, error) {
	s.operations.Lock()
	defer s.operations.Unlock()
	p := s.snapshot()
	switch r.Action {
	case "status":
		s.mu.Lock()
		status := s.status
		s.mu.Unlock()
		return map[string]any{"signedIn": p.phase() != signedOut, "status": status, "realmID": p.RealmID, "receiverID": p.DeviceID, "clients": p.Clients}, nil
	case "start":
		if p.phase() != signedOut {
			return nil, fmt.Errorf("Disconnect this receiver's account before signing in again")
		}
		if err := s.api.checkin(ctx, p.DeviceID, ""); err != nil {
			return nil, err
		}
		a := &attempt{State: randomToken(), Verifier: randomToken(), Token: randomToken(), Expires: time.Now().Add(10 * time.Minute)}
		verifierDigest := sha256.Sum256([]byte(a.Verifier))
		nonceHash := digest(randomToken())
		var answer struct {
			AuthorizationURL string `json:"authorizationURL"`
		}
		if err := s.api.call(ctx, "POST", "auth/apple/start", "", map[string]any{
			"state": a.State, "verifierHash": base64.RawURLEncoding.EncodeToString(verifierDigest[:]), "nonceHash": nonceHash, "deviceID": p.DeviceID,
		}, &answer); err != nil {
			return nil, err
		}
		u, err := url.Parse(answer.AuthorizationURL)
		if err != nil || u.Scheme != "https" || u.Host != "appleid.apple.com" || u.Query().Get("state") != a.State || u.Query().Get("nonce") != nonceHash || u.Query().Get("redirect_uri") != s.api.base+"auth/apple/callback" || u.Query().Get("client_id") != "com.acgao.AirTrafficControl.siwa" {
			return nil, fmt.Errorf("Invalid Apple sign-in address")
		}
		s.pending = a
		return map[string]any{"authorizationURL": answer.AuthorizationURL, "state": a.State, "callbackScheme": callbackScheme}, nil
	case "complete":
		a := s.pending
		if a == nil || time.Now().After(a.Expires) || r.State != a.State || r.Ticket == "" {
			return nil, fmt.Errorf("This receiver sign-in has expired")
		}
		if err := s.api.call(ctx, "POST", "auth/apple/complete", "", map[string]any{
			"state": a.State, "ticket": r.Ticket, "verifier": a.Verifier, "sessionToken": a.Token,
		}, nil); err != nil {
			return nil, err
		}
		s.mu.Lock()
		s.state.Session = a.Token
		s.state.Clients = map[string]string{}
		s.state.PublicKeys = map[string]string{}
		err := s.saveLocked()
		s.mu.Unlock()
		if err != nil {
			return nil, err
		}
		s.pending = nil
		s.notify()
		return map[string]any{"signedIn": true}, nil
	case "sponsor":
		if p.phase() != enrolled {
			return nil, fmt.Errorf("Wait until the receiver connects to remote access")
		}
		var req struct {
			DeviceID  string `json:"deviceID"`
			AppID     string `json:"appID"`
			Label     string `json:"label"`
			PublicKey string `json:"publicKey"`
		}
		if json.Unmarshal(r.Request, &req) != nil || req.DeviceID == "" || req.AppID != "airbear-ios" {
			return nil, fmt.Errorf("Invalid AirBear device request")
		}
		var members struct {
			Members []struct {
				DeviceID string   `json:"deviceID"`
				Hosts    []string `json:"hosts"`
			}
		}
		if err := s.api.call(ctx, "GET", "remote/members?realm="+url.QueryEscape(p.RealmID), p.Session, nil, &members); err != nil {
			return nil, err
		}
		hosts := []string{p.DeviceID}
		for _, m := range members.Members {
			if m.DeviceID == req.DeviceID {
				for _, h := range m.Hosts {
					if h != p.DeviceID {
						hosts = append(hosts, h)
					}
				}
			}
		}
		if len(hosts) > 20 {
			return nil, fmt.Errorf("This device already has the maximum number of remote receivers")
		}
		var answer map[string]any
		if err := s.api.call(ctx, "POST", "remote/sponsorships", p.Session, map[string]any{"request": r.Request, "realmID": p.RealmID, "hosts": hosts}, &answer); err != nil {
			return nil, err
		}
		s.mu.Lock()
		s.state.Clients[req.DeviceID] = req.Label
		s.state.PublicKeys[req.DeviceID] = req.PublicKey
		err := s.saveLocked()
		s.mu.Unlock()
		if err != nil {
			return nil, err
		}
		answer["receiverID"] = p.DeviceID
		return answer, nil
	case "revoke":
		// This receiver's permission is independent of other receivers in the account.
		s.mu.Lock()
		delete(s.state.Clients, r.DeviceID)
		delete(s.state.PublicKeys, r.DeviceID)
		err := s.saveLocked()
		for conn, id := range s.connections {
			if id == r.DeviceID {
				_ = conn.Close()
			}
		}
		s.mu.Unlock()
		return map[string]any{}, err
	case "disconnect":
		// Leave first: a failed request preserves a working connection and its credentials.
		if p.phase() == enrolled {
			if err := s.api.call(ctx, "POST", "remote/leave", p.Session, map[string]any{"deviceID": p.DeviceID, "realmID": p.RealmID}, nil); err != nil {
				if !authorizationEnded(err) {
					return nil, err
				}
			}
		}
		if p.phase() != signedOut {
			if err := s.api.call(ctx, "DELETE", "account/session", p.Session, nil, nil); err != nil {
				if !authorizationEnded(err) {
					return nil, err
				}
			}
		}
		s.mu.Lock()
		s.state = persisted{DeviceID: p.DeviceID, Clients: map[string]string{}, PublicKeys: map[string]string{}}
		err := s.saveLocked()
		for c := range s.connections {
			_ = c.Close()
		}
		s.mu.Unlock()
		s.pending = nil
		s.proofMu.Lock()
		s.proof = cachedProof{}
		s.proofMu.Unlock()
		s.notify()
		return map[string]any{}, err
	}
	return nil, fmt.Errorf("Unknown remote access action")
}

func authorizationEnded(err error) bool {
	var failure *apiError
	return errors.As(err, &failure) && (failure.Status == 401 || failure.Status == 403)
}

func (s *service) run(ctx context.Context) {
	for ctx.Err() == nil {
		p := s.snapshot()
		if p.phase() != signedOut {
			s.connected(ctx, p)
		} else {
			s.setStatus("Off")
		}
		select {
		case <-ctx.Done():
			return
		case <-s.wake:
		case <-time.After(30 * time.Second):
		}
	}
}

// A connected receiver's checks. The node's own state is local and free, so it is read often: Cosmic
// deletes the node of a receiver that was removed or left, and tsnet then reports NeedsLogin. Asking
// Cosmic whether the session still stands costs it a request and half a dozen database reads from
// every receiver there is, so that is asked a few times an hour: 1.13.0 asked every 30 seconds,
// 2,880 requests a day from each receiver. A viewer's connection is checked against Cosmic as it
// arrives (proofFor), so a revoked session admits no one in the meantime.
const (
	localCheckInterval = 30 * time.Second
	statusInterval     = 15 * time.Minute
	statusIntervalMax  = time.Hour
	checkinInterval    = time.Hour
)

// jittered is a time within a tenth either side of d, so receivers that started together do not ask together.
func jittered(d time.Duration, random func() float64) time.Duration {
	return time.Duration(float64(d) * (0.9 + 0.2*random()))
}

// afterStatus is how long to wait before asking Cosmic for its status again. After an answer it is
// the usual interval. After failures in a row (Cosmic out of reach, busy, or limiting this receiver)
// it doubles with each, to an hour at most, and is never less than the Retry-After Cosmic gave.
func afterStatus(err error, failures int, random func() float64) time.Duration {
	wait := statusInterval
	for i := 1; i < failures && wait < statusIntervalMax; i++ {
		wait *= 2
	}
	if wait > statusIntervalMax {
		wait = statusIntervalMax
	}
	wait = jittered(wait, random)
	var failure *apiError
	if errors.As(err, &failure) && failure.RetryAfter > wait {
		wait = min(failure.RetryAfter, 6*time.Hour)
	}
	return wait
}

func (s *service) setStatus(status string) { s.mu.Lock(); s.status = status; s.mu.Unlock() }
func (s *service) connected(ctx context.Context, p persisted) {
	s.setStatus("Connecting")
	if err := s.api.checkin(ctx, p.DeviceID, p.Session); err != nil {
		s.setStatus(err.Error())
		return
	}
	stateDir := filepath.Join(s.dir, "node")
	if p.phase() == awaitingRealm {
		if err := os.RemoveAll(stateDir); err != nil {
			s.setStatus("Cannot reset remote node state")
			return
		}
	}
	var key string
	_, stateErr := os.Stat(filepath.Join(stateDir, "tailscaled.state"))
	if p.phase() == awaitingRealm || errors.Is(stateErr, os.ErrNotExist) {
		joinCtx, cancel := context.WithTimeout(ctx, 55*time.Second)
		joined, err := s.api.join(joinCtx, p.DeviceID, p.Session)
		cancel()
		if err != nil {
			s.setStatus(err.Error())
			return
		}
		p.RealmID = joined.RealmID
		p.NodeName = joined.NodeName
		p.ControlURL = joined.ControlURL
		key = joined.AuthKey
		s.mu.Lock()
		if s.state.Session != p.Session {
			s.mu.Unlock()
			return
		}
		s.state.RealmID = p.RealmID
		s.state.NodeName = p.NodeName
		s.state.ControlURL = p.ControlURL
		err = s.saveLocked()
		s.mu.Unlock()
		if err != nil {
			s.setStatus("Cannot save remote access state")
			return
		}
	}
	node := &tsnet.Server{Dir: stateDir, Hostname: p.NodeName, ControlURL: p.ControlURL, AuthKey: key, Logf: func(string, ...any) {}}
	defer node.Close()
	upCtx, cancel := context.WithTimeout(ctx, 40*time.Second)
	_, err := node.Up(upCtx)
	cancel()
	if err != nil {
		detail := err.Error()
		for _, secret := range []string{key, p.Session} {
			if secret != "" {
				detail = strings.ReplaceAll(detail, secret, "[redacted]")
			}
		}
		if len(detail) > 300 {
			detail = detail[:300]
		}
		log.Printf("Remote node startup failed: %s", detail)
		// Reset stored state only when the engine confirms the node needs authentication.
		if local, e := node.LocalClient(); e == nil {
			if status, e := local.Status(ctx); e == nil && (status.BackendState == "NeedsLogin" || status.BackendState == "NeedsMachineAuth") {
				_ = node.Close()
				_ = os.RemoveAll(stateDir)
			}
		}
		s.setStatus("Remote network is unavailable; retrying")
		return
	}
	listener, err := node.Listen("tcp", ":30101")
	if err != nil {
		s.setStatus("Cannot open remote access listener")
		return
	}
	defer listener.Close()
	s.setStatus("Connected")
	ended := make(chan struct{})
	slots := make(chan struct{}, 64)
	go func() {
		defer close(ended)
		for {
			conn, err := listener.Accept()
			if err != nil {
				return
			}
			select {
			case slots <- struct{}{}:
				go func() { defer func() { <-slots }(); s.gateway(ctx, conn, p) }()
			default:
				_ = conn.Close()
			}
		}
	}()
	ticker := time.NewTicker(localCheckInterval)
	defer ticker.Stop()
	// The check-in above has just shown the session stands.
	nextStatus := time.Now().Add(jittered(statusInterval, rand.Float64))
	nextCheckin := time.Now().Add(checkinInterval)
	failures := 0
	for {
		select {
		case <-ctx.Done():
			return
		case <-ended:
			return
		case <-s.wake:
			return
		case <-ticker.C:
			now := time.Now()
			if !now.Before(nextStatus) {
				// Session revocation must close listeners, even while WireGuard remains healthy.
				var status struct {
					Enabled bool `json:"enabled"`
				}
				err := s.api.call(ctx, "GET", "remote/status", p.Session, nil, &status)
				if err != nil {
					if authorizationEnded(err) {
						s.setStatus("Sign in again to enable remote access")
						return
					}
					failures++
				} else if !status.Enabled {
					s.setStatus("Remote access is disabled in Cosmic")
					return
				} else {
					failures = 0
				}
				nextStatus = now.Add(afterStatus(err, failures, rand.Float64))
			}
			if !now.Before(nextCheckin) {
				_ = s.api.checkin(ctx, p.DeviceID, p.Session)
				nextCheckin = now.Add(checkinInterval)
			}
			if local, e := node.LocalClient(); e == nil {
				if state, e := local.Status(ctx); e == nil && state.BackendState == "NeedsLogin" {
					_ = listener.Close()
					_ = node.Close()
					_ = os.RemoveAll(stateDir)
					return
				}
			}
		}
	}
}

func main() {
	dir := flag.String("state-dir", "/var/lib/airbear/remote", "Private state directory")
	socket := flag.String("socket", "/run/airbear/remote.sock", "Local admin control socket")
	identity := flag.String("receiver", "/var/lib/airbear/admin.json", "Receiver identity file")
	staging := flag.Bool("staging", false, "Use the separate Cosmic staging service")
	flag.Parse()
	if err := os.MkdirAll(*dir, 0700); err != nil {
		log.Fatal(err)
	}
	if err := os.Chmod(*dir, 0700); err != nil {
		log.Fatal(err)
	}
	lock, err := os.OpenFile(filepath.Join(*dir, "lock"), os.O_CREATE|os.O_RDWR, 0600)
	if err != nil {
		log.Fatal("Cannot lock remote state")
	}
	defer lock.Close()
	if syscall.Flock(int(lock.Fd()), syscall.LOCK_EX|syscall.LOCK_NB) != nil {
		log.Fatal("Remote access is already running")
	}
	var receiver struct {
		ID string `json:"id"`
	}
	b, err := os.ReadFile(*identity)
	if err != nil {
		log.Fatal("Receiver identity is unavailable; retry after airbear-admin starts")
	}
	if json.Unmarshal(b, &receiver) != nil || receiver.ID == "" {
		log.Fatal("Receiver identity is invalid")
	}
	s := &service{api: newAPI(*staging), dir: *dir, wake: make(chan struct{}, 1), connections: map[net.Conn]string{}, status: "Off"}
	s.state = persisted{DeviceID: receiver.ID, Clients: map[string]string{}, PublicKeys: map[string]string{}}
	if b, e := os.ReadFile(filepath.Join(*dir, "account.json")); e == nil {
		if json.Unmarshal(b, &s.state) != nil || s.state.DeviceID != receiver.ID {
			log.Fatal("Remote state does not belong to this receiver")
		}
	} else if !errors.Is(e, os.ErrNotExist) {
		log.Fatal("Cannot read remote state")
	}
	if s.state.Clients == nil {
		s.state.Clients = map[string]string{}
	}
	if s.state.PublicKeys == nil {
		s.state.PublicKeys = map[string]string{}
	}
	ctx, cancel := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer cancel()
	_ = os.Remove(*socket)
	listener, err := net.Listen("unix", *socket)
	if err != nil {
		log.Fatal(err)
	}
	defer listener.Close()
	if err := os.Chmod(*socket, 0600); err != nil {
		log.Fatal(err)
	}
	runDone := make(chan struct{})
	go func() { defer close(runDone); s.run(ctx) }()
	go func() {
		<-ctx.Done()
		_ = listener.Close()
		s.mu.Lock()
		for c := range s.connections {
			_ = c.Close()
		}
		s.mu.Unlock()
	}()
	for {
		conn, err := listener.Accept()
		if err != nil {
			break
		}
		go func() {
			defer conn.Close()
			_ = conn.SetDeadline(time.Now().Add(55 * time.Second))
			var request controlRequest
			if json.NewDecoder(io.LimitReader(conn, 65537)).Decode(&request) != nil {
				return
			}
			result, err := s.control(ctx, request)
			if err != nil {
				_ = json.NewEncoder(conn).Encode(map[string]any{"ok": false, "message": err.Error()})
			} else {
				_ = json.NewEncoder(conn).Encode(map[string]any{"ok": true, "remote": result})
			}
		}()
	}
	select {
	case <-runDone:
	case <-time.After(15 * time.Second):
	}
}
