package group

import (
	"context"
	"math/rand/v2"
	"net"
	"net/url"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/sagernet/sing-box/adapter"
	"github.com/sagernet/sing-box/adapter/outbound"
	C "github.com/sagernet/sing-box/constant"
	"github.com/sagernet/sing-box/log"
	"github.com/sagernet/sing-box/option"
	"github.com/sagernet/sing/common"
	E "github.com/sagernet/sing/common/exceptions"
	M "github.com/sagernet/sing/common/metadata"
	N "github.com/sagernet/sing/common/network"
	"github.com/sagernet/sing/contrab/freelru"
	"github.com/sagernet/sing/contrab/maphash"
	"github.com/sagernet/sing/service"

	"golang.org/x/net/publicsuffix"
)

func RegisterSmart(registry *outbound.Registry) {
	outbound.Register[option.SmartOutboundOptions](registry, C.TypeSmart, NewSmart)
}

type smartKey struct{ Network, Site string }

type Smart struct {
	outbound.Adapter
	manager            adapter.OutboundManager
	nodes              []adapter.Outbound
	fallback           string
	sticky             *freelru.Cache[smartKey, adapter.Outbound]
	stickyInsert       sync.Mutex
	policy             atomic.Pointer[PolicyUpdate]
	transport, address string
	rate               float64
	events             chan smartEvent
}

func NewSmart(ctx context.Context, _ adapter.Router, _ log.ContextLogger, tag string, options option.SmartOutboundOptions) (adapter.Outbound, error) {
	tags := options.Outbounds
	if len(tags) == 0 || options.StickyTTL < 0 {
		return nil, E.New("smart requires outbounds and a nonnegative sticky_ttl")
	}
	for i, name := range tags {
		if name == "" || name == tag || slices.Contains(tags[:i], name) {
			return nil, E.New("invalid or duplicate smart outbound: ", name)
		}
	}
	s := &Smart{
		Adapter:  outbound.NewAdapter(C.TypeSmart, tag, []string{N.NetworkTCP, N.NetworkUDP}, tags),
		manager:  service.FromContext[adapter.OutboundManager](ctx),
		fallback: options.FallbackOutbound,
		rate:     1,
		events:   make(chan smartEvent, 1024),
	}
	if s.fallback == "" {
		s.fallback = tags[0]
	} else if !slices.Contains(tags, s.fallback) {
		return nil, E.New("fallback_outbound must be in outbounds")
	}
	if options.SampleRate != nil {
		s.rate = *options.SampleRate
	}
	if s.rate < 0 || s.rate > 1 {
		return nil, E.New("sample_rate must be between 0 and 1")
	}
	u, err := url.Parse(options.ControllerAddr)
	if err != nil || u.User != nil || u.RawQuery != "" || u.Fragment != "" {
		return nil, E.New("invalid controller_addr")
	}
	switch {
	case u.Scheme == "unix" && u.Host == "" && strings.HasPrefix(u.Path, "/"):
		s.transport, s.address = "unix", u.Path
	case u.Scheme == "tcp" && u.Hostname() != "" && u.Port() != "" && u.Path == "":
		s.transport, s.address = "tcp", u.Host
	default:
		return nil, E.New("expected unix:///path or tcp://host:port for controller_addr")
	}
	if options.StickyTTL > 0 {
		s.sticky = common.Must1(freelru.New[smartKey, adapter.Outbound](4096, maphash.NewHasher[smartKey]().Hash32, true))
		s.sticky.SetLifetime(time.Duration(options.StickyTTL))
	}
	return s, nil
}

func (s *Smart) Start(stage adapter.StartStage, scope *adapter.Scope) error {
	if stage != adapter.StartStateStart {
		return nil
	}
	for _, tag := range s.Dependencies() {
		node, ok := s.manager.Outbound(tag)
		if !ok {
			return E.New("smart outbound not found: ", tag)
		}
		s.nodes = append(s.nodes, node)
	}
	done := make(chan struct{})
	go func() { defer close(done); s.run(scope.Context()) }()
	scope.Add(func() error { <-done; return nil })
	return nil
}

func smartSite(dst M.Socksaddr) string {
	if dst.Fqdn == "" {
		return dst.Addr.Unmap().String()
	}
	host := strings.ToLower(strings.TrimSuffix(dst.Fqdn, "."))
	if site, err := publicsuffix.EffectiveTLDPlusOne(host); err == nil {
		return site
	}
	return host
}

func (s *Smart) choose(key smartKey) adapter.Outbound {
	p := s.policy.Load()
	if p != nil && s.sticky != nil {
		if node, ok := s.sticky.Get(key); ok && slices.Contains(node.Network(), key.Network) {
			return node
		}
	}
	var best adapter.Outbound
	var score float64
	explore := p != nil && rand.Float64() < p.Epsilon
	count := 0
	var features [3]string
	if p != nil {
		features = [3]string{"bias", "network:" + key.Network, "bucket:" + p.ContextBuckets[key.Site]}
	}
	for _, node := range s.nodes {
		if !slices.Contains(node.Network(), key.Network) {
			continue
		}
		if explore {
			count++
			if rand.IntN(count) == 0 {
				best = node
			}
			continue
		}
		var value float64
		if p != nil {
			weights := p.FeatureWeights[node.Tag()]
			for _, feature := range features {
				value += weights[feature]
			}
		}
		if best == nil || value > score || (value == score && node.Tag() == s.fallback) {
			best, score = node, value
		}
	}
	if best != nil && p != nil && s.sticky != nil {
		// Concurrent first requests may explore different nodes. Keep the first winner.
		s.stickyInsert.Lock()
		defer s.stickyInsert.Unlock()
		if node, ok := s.sticky.Get(key); ok && slices.Contains(node.Network(), key.Network) {
			return node
		}
		s.sticky.Add(key, best)
	}
	return best
}

func (s *Smart) DialContext(ctx context.Context, network string, destination M.Socksaddr) (net.Conn, error) {
	key := smartKey{N.NetworkName(network), smartSite(destination)}
	node := s.choose(key)
	if node == nil {
		return nil, N.ErrUnknownNetwork
	}
	if rand.Float64() >= s.rate {
		return node.DialContext(ctx, network, destination)
	}
	m := s.measure(key, node.Tag(), destination)
	conn, err := node.DialContext(ctx, network, destination)
	if !m.connected(err) {
		return nil, err
	}
	wrapped := &smartConn{conn, m}
	if closer, ok := N.UnwrapWriter(conn).(N.WriteCloser); ok {
		return struct {
			*smartConn
			N.WriteCloser
		}{wrapped, closer}, nil
	}
	return wrapped, nil
}

func (s *Smart) ListenPacket(ctx context.Context, destination M.Socksaddr) (net.PacketConn, error) {
	key := smartKey{N.NetworkUDP, smartSite(destination)}
	node := s.choose(key)
	if node == nil {
		return nil, N.ErrUnknownNetwork
	}
	if rand.Float64() >= s.rate {
		return node.ListenPacket(ctx, destination)
	}
	m := s.measure(key, node.Tag(), destination)
	conn, err := node.ListenPacket(ctx, destination)
	if !m.connected(err) {
		return nil, err
	}
	return &smartPacketConn{conn, m}, nil
}
