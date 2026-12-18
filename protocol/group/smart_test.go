package group

import (
	"bufio"
	"context"
	"encoding/json"
	"io"
	"net"
	"testing"
	"time"

	"github.com/sagernet/sing-box/adapter"
	"github.com/sagernet/sing-box/adapter/outbound"
	"github.com/sagernet/sing-box/option"
	"github.com/sagernet/sing/common/json/badoption"
	M "github.com/sagernet/sing/common/metadata"
	N "github.com/sagernet/sing/common/network"
)

type smartNode struct {
	outbound.Adapter
	N.Dialer
}

func testSmart(t testing.TB, ttl time.Duration) *Smart {
	t.Helper()
	o, err := NewSmart(t.Context(), nil, nil, "group", option.SmartOutboundOptions{Outbounds: []string{"a", "b"}, FallbackOutbound: "b", StickyTTL: badoption.Duration(ttl), ControllerAddr: "tcp://127.0.0.1:9909"})
	if err != nil {
		t.Fatal(err)
	}
	s := o.(*Smart)
	for _, tag := range s.Dependencies() {
		s.nodes = append(s.nodes, &smartNode{outbound.NewAdapter("direct", tag, []string{"tcp", "udp"}, nil), N.SystemDialer})
	}
	return s
}

func TestSmartSelection(t *testing.T) {
	s := testSmart(t, 30*time.Millisecond)
	key := smartKey{"tcp", smartSite(M.Socksaddr{Fqdn: "WWW.Example.Co.UK."})}
	if key.Site != "example.co.uk" || smartSite(M.ParseSocksaddr("[::1]:80")) != "::1" || s.choose(key).Tag() != "b" {
		t.Fatal(key)
	}
	s.policy.Store(&PolicyUpdate{FeatureWeights: map[string]map[string]float64{"a": {"bucket:x": 3}, "b": {"bias": 2, "network:udp": 2}}, ContextBuckets: map[string]string{key.Site: "x"}})
	if s.choose(key).Tag() != "a" || s.choose(smartKey{"udp", key.Site}).Tag() != "b" {
		t.Fatal("context scores")
	}
	s.policy.Store(&PolicyUpdate{})
	if s.choose(key).Tag() != "a" {
		t.Fatal("sticky entry lost")
	}
	time.Sleep(60 * time.Millisecond)
	if s.choose(key).Tag() != "b" {
		t.Fatal("expired entry reused")
	}
}

func TestSmartDisconnect(t *testing.T) {
	s := testSmart(t, time.Minute)
	server, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer server.Close()
	s.address = server.Addr().String()
	ctx, cancel := context.WithCancel(t.Context())
	done := make(chan struct{})
	go func() { defer close(done); s.run(ctx) }()
	defer func() { cancel(); <-done }()
	key := smartKey{"tcp", "example.org"}
	for range 2 {
		server.(*net.TCPListener).SetDeadline(time.Now().Add(3 * time.Second))
		peer, err := server.Accept()
		if err != nil {
			t.Fatal(err)
		}
		peer.SetDeadline(time.Now().Add(2 * time.Second))
		io.WriteString(peer, `{"feature_weights":{"a":{"bias":1}},"context_buckets":{},"epsilon":0}`+"\n")
		waitSmart(t, s, key, "a")
		io.WriteString(peer, `{"feature_weights":{},"context_buckets":{},"epsilon":2}`+"\n")
		m := s.measure(key, "a", M.Socksaddr{Fqdn: key.Site})
		m.connected(io.ErrClosedPipe)
		var event smartEvent
		if err = json.NewDecoder(bufio.NewReader(peer)).Decode(&event); err != nil || event.Status != "dial_error" || event.Target != key.Site || event.ID == "" || event.Decision != m.start.UnixMicro() {
			t.Fatal(event, err)
		}
		peer.Close()
		waitSmart(t, s, key, "b")
	}
}

func waitSmart(t *testing.T, s *Smart, key smartKey, tag string) {
	t.Helper()
	deadline := time.Now().Add(time.Second)
	for s.choose(key).Tag() != tag {
		if time.Now().After(deadline) {
			t.Fatal("expected", tag)
		}
		time.Sleep(time.Millisecond)
	}
}

func TestSmartCounters(t *testing.T) {
	s := testSmart(t, 0)
	dst := M.ParseSocksaddr("127.0.0.1:1234")
	left, right := net.Pipe()
	defer right.Close()
	c := &smartConn{left, s.measure(smartKey{"tcp", "127.0.0.1"}, "a", dst)}
	go func() { io.ReadFull(right, make([]byte, 2)); right.Write([]byte("abc")) }()
	c.SetDeadline(time.Now().Add(time.Second))
	c.Write([]byte("hi"))
	c.Read(make([]byte, 4))
	c.Close()
	c.Close()
	if e := <-s.events; e.Up != 2 || e.Down != 3 || e.TTFB <= 0 || e.Duration < e.TTFB || e.Status != "ok" || len(s.events) != 0 {
		t.Fatal(e)
	}
	udp, err := net.ListenPacket("udp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer udp.Close()
	p, err := s.ListenPacket(t.Context(), dst)
	if err != nil {
		t.Fatal(err)
	}
	deadline := time.Now().Add(time.Second)
	udp.SetDeadline(deadline)
	p.SetDeadline(deadline)
	p.WriteTo([]byte("abcd"), udp.LocalAddr())
	_, addr, err := udp.ReadFrom(make([]byte, 8))
	if err != nil {
		t.Fatal(err)
	}
	udp.WriteTo([]byte("z"), addr)
	p.ReadFrom(make([]byte, 8))
	p.Close()
	if e := <-s.events; e.Up != 4 || e.Down != 1 || e.Network != "udp" || e.Tag != "b" || e.Status != "ok" {
		t.Fatal(e)
	}
	for range cap(s.events) + 1 {
		s.measure(smartKey{}, "a", dst).finish("ok")
	}
	if len(s.events) != cap(s.events) {
		t.Fatal("queue not saturated")
	}
}

func BenchmarkSmartSelection(b *testing.B) {
	s := testSmart(b, time.Minute)
	s.policy.Store(&PolicyUpdate{})
	dst := M.Socksaddr{Fqdn: "www.example.co.uk"}
	for b.Loop() {
		s.choose(smartKey{"tcp", smartSite(dst)})
	}
}

var _ adapter.Outbound = (*Smart)(nil)
