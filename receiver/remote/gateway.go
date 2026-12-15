package main

import (
	"bufio"
	"bytes"
	"context"
	"crypto/ecdsa"
	"crypto/ed25519"
	"crypto/elliptic"
	"crypto/sha256"
	"encoding/base64"
	"encoding/binary"
	"encoding/json"
	"fmt"
	"io"
	"math/big"
	"net"
	"net/netip"
	"net/url"
	"slices"
	"strconv"
	"time"
)

type assertion struct {
	Kid       string `json:"kid"`
	Payload   string `json:"payload"`
	Signature string `json:"signature"`
}
type claims struct {
	V         int      `json:"v"`
	Project   string   `json:"project"`
	Realm     string   `json:"realm"`
	Role      string   `json:"role"`
	Sponsor   string   `json:"sponsor"`
	Device    string   `json:"device"`
	App       string   `json:"app"`
	Addresses []string `json:"addresses"`
	Iat       int64    `json:"iat"`
	Exp       int64    `json:"exp"`
}
type workerKey struct {
	Kid       string `json:"kid"`
	PublicKey string `json:"publicKey"`
}
type cachedProof struct {
	Identity assertion
	Claims   claims
	Keys     []workerKey
	Fetched  time.Time
}

func (s *service) proofFor(ctx context.Context, p persisted) (cachedProof, error) {
	s.proofMu.Lock()
	defer s.proofMu.Unlock()
	if time.Now().UnixMilli() < s.proof.Claims.Exp-300000 && time.Since(s.proof.Fetched) < time.Hour && s.proof.Claims.Realm == p.RealmID {
		return s.proof, nil
	}
	var proof cachedProof
	if err := s.api.call(ctx, "GET", "remote/identity?realm="+url.QueryEscape(p.RealmID), p.Session, nil, &proof.Identity); err != nil {
		return proof, err
	}
	var keys struct {
		Keys []workerKey `json:"keys"`
	}
	if err := s.api.call(ctx, "GET", "remote/keys", "", nil, &keys); err != nil {
		return proof, err
	}
	proof.Keys = keys.Keys
	var err error
	proof.Claims, err = verifyAssertion(proof.Identity, proof.Keys, "", p.RealmID, time.Now())
	if err != nil {
		return proof, err
	}
	proof.Fetched = time.Now()
	s.proof = proof
	return proof, nil
}

func verifyAssertion(a assertion, keys []workerKey, address, realm string, now time.Time) (claims, error) {
	var c claims
	sig, e := base64.RawURLEncoding.DecodeString(a.Signature)
	if e != nil {
		return c, fmt.Errorf("Invalid identity")
	}
	valid := false
	for _, key := range keys {
		if key.Kid == a.Kid {
			raw, e := base64.RawURLEncoding.DecodeString(key.PublicKey)
			if e == nil && len(raw) == ed25519.PublicKeySize {
				valid = ed25519.Verify(ed25519.PublicKey(raw), []byte(a.Payload), sig)
			}
		}
	}
	if !valid {
		return c, fmt.Errorf("Invalid identity signature")
	}
	data, e := base64.RawURLEncoding.DecodeString(a.Payload)
	if e != nil || json.Unmarshal(data, &c) != nil {
		return c, fmt.Errorf("Invalid identity claims")
	}
	t := now.UnixMilli()
	if c.V != 1 || c.Project != "airbear" || c.Realm != realm || c.Iat > t+60000 || c.Exp < t-60000 || c.Exp <= c.Iat || c.Exp-c.Iat > 3660000 || c.Device == "" || c.Sponsor == "" {
		return c, fmt.Errorf("Identity is expired or belongs to another realm")
	}
	if address != "" {
		ip, e := netip.ParseAddr(address)
		if e != nil {
			return c, fmt.Errorf("Invalid peer address")
		}
		found := false
		for _, candidate := range c.Addresses {
			other, e := netip.ParseAddr(candidate)
			if e == nil && other.Unmap() == ip.Unmap() {
				found = true
			}
		}
		if !found {
			return c, fmt.Errorf("Identity does not match the connection")
		}
	}
	return c, nil
}

func exchangeIdentity(conn net.Conn, mine assertion) (assertion, error) {
	var theirs assertion
	data, err := json.Marshal(mine)
	if err != nil {
		return theirs, err
	}
	header := make([]byte, 8)
	copy(header, "CRH1")
	binary.BigEndian.PutUint32(header[4:], uint32(len(data)))
	if _, err = io.Copy(conn, bytes.NewReader(append(header, data...))); err != nil {
		return theirs, err
	}
	if _, err = io.ReadFull(conn, header); err != nil {
		return theirs, err
	}
	n := binary.BigEndian.Uint32(header[4:])
	if string(header[:4]) != "CRH1" || n == 0 || n > 16384 {
		return theirs, fmt.Errorf("Invalid identity frame")
	}
	data = make([]byte, n)
	if _, err = io.ReadFull(conn, data); err != nil {
		return theirs, err
	}
	err = json.Unmarshal(data, &theirs)
	return theirs, err
}

var allowedPorts = []int{30047, 30003, 8001, 5010, 15550, 15555, 30979, 30978, 4030, 4410, 4411, 4420, 4421, 3411, 10110, 30100, 30200}

func (s *service) gateway(ctx context.Context, conn net.Conn, p persisted) {
	defer conn.Close()
	defer func() { s.mu.Lock(); delete(s.connections, conn); s.mu.Unlock() }()
	s.mu.Lock()
	s.connections[conn] = ""
	s.mu.Unlock()
	_ = conn.SetDeadline(time.Now().Add(20 * time.Second))
	proof, err := s.proofFor(ctx, p)
	if err != nil {
		return
	}
	theirs, err := exchangeIdentity(conn, proof.Identity)
	if err != nil {
		return
	}
	host, _, err := net.SplitHostPort(conn.RemoteAddr().String())
	if err != nil {
		return
	}
	peer, err := verifyAssertion(theirs, proof.Keys, host, p.RealmID, time.Now())
	if err != nil {
		// A rotation may introduce an additional verification key during a connection.
		if slices.ContainsFunc(proof.Keys, func(key workerKey) bool { return key.Kid == theirs.Kid }) {
			return
		}
		s.proofMu.Lock()
		s.proof = cachedProof{}
		s.proofMu.Unlock()
		proof, e := s.proofFor(ctx, p)
		if e != nil {
			return
		}
		peer, err = verifyAssertion(theirs, proof.Keys, host, p.RealmID, time.Now())
		if err != nil {
			return
		}
	}
	s.mu.Lock()
	_, approved := s.state.Clients[peer.Device]
	publicKey := s.state.PublicKeys[peer.Device]
	approved = approved && s.state.Session == p.Session && peer.App == "airbear-ios" && peer.Sponsor == proof.Claims.Sponsor
	if approved {
		s.connections[conn] = peer.Device
	}
	s.mu.Unlock()
	if !approved {
		return
	}
	challenge := randomToken()
	if json.NewEncoder(conn).Encode(map[string]string{"challenge": challenge}) != nil {
		return
	}
	reader := bufio.NewReaderSize(conn, 4096)
	line, err := reader.ReadSlice('\n')
	if err != nil || len(line) > 4096 {
		return
	}
	var request struct {
		Port      int    `json:"port"`
		Signature string `json:"signature"`
	}
	if json.Unmarshal(line, &request) != nil || !slices.Contains(allowedPorts, request.Port) {
		return
	}
	// Pin the approved key as well as the Cosmic identity. Another device cannot
	// claim a saved device ID and inherit this receiver's local approval.
	message := streamSigningString(p.RealmID, p.DeviceID, challenge, request.Port)
	if !verifyDeviceKey(publicKey, request.Signature, message) {
		return
	}
	dial := s.dialContext
	if dial == nil {
		dial = (&net.Dialer{Timeout: 5 * time.Second, KeepAlive: 30 * time.Second}).DialContext
	}
	local, err := dial(ctx, "tcp", net.JoinHostPort("127.0.0.1", strconv.Itoa(request.Port)))
	if err != nil {
		_, _ = io.WriteString(conn, "{\"ok\":false}\n")
		return
	}
	defer local.Close()
	if _, err = io.WriteString(conn, "{\"ok\":true}\n"); err != nil {
		return
	}
	_ = conn.SetDeadline(time.Time{})
	done := make(chan struct{}, 1)
	go func() { _, _ = io.Copy(local, reader); _ = local.Close(); _ = conn.Close(); done <- struct{}{} }()
	_, _ = io.Copy(conn, local)
	_ = local.Close()
	_ = conn.Close()
	<-done
}

func streamSigningString(realm, receiver, challenge string, port int) string {
	return "airbear-stream-v1\n" + realm + "\n" + receiver + "\n" + challenge + "\n" + strconv.Itoa(port)
}

func verifyDeviceKey(publicKey, signature, message string) bool {
	key, e := base64.RawURLEncoding.DecodeString(publicKey)
	if e != nil {
		return false
	}
	x, y := elliptic.Unmarshal(elliptic.P256(), key)
	if x == nil {
		return false
	}
	sig, e := base64.RawURLEncoding.DecodeString(signature)
	if e != nil || len(sig) != 64 {
		return false
	}
	hash := sha256.Sum256([]byte(message))
	return ecdsa.Verify(&ecdsa.PublicKey{Curve: elliptic.P256(), X: x, Y: y}, hash[:], new(big.Int).SetBytes(sig[:32]), new(big.Int).SetBytes(sig[32:]))
}
