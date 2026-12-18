package group

import (
	"errors"
	"io"
	"net"
	"sync/atomic"
	"time"

	M "github.com/sagernet/sing/common/metadata"
)

type smartEvent struct {
	ID        string `json:"event_id"`
	Decision  int64  `json:"decision_us"`
	Target    string `json:"target"`
	Site      string `json:"site"`
	Network   string `json:"network"`
	Tag       string `json:"tag"`
	Handshake int64  `json:"handshake_us"`
	TTFB      int64  `json:"ttfb_us"`
	Up        int64  `json:"up"`
	Down      int64  `json:"down"`
	Duration  int64  `json:"duration_us"`
	Status    string `json:"status"`
}

type smartMeasure struct {
	events          chan<- smartEvent
	event           smartEvent
	start           time.Time
	up, down, first atomic.Int64
	failed, closed  atomic.Bool
}

func (s *Smart) measure(key smartKey, tag string, dst M.Socksaddr) *smartMeasure {
	start := time.Now()
	return &smartMeasure{
		events: s.events, start: start,
		event: smartEvent{Decision: start.UnixMicro(), Target: dst.AddrString(), Site: key.Site, Network: key.Network, Tag: tag},
	}
}

func (m *smartMeasure) connected(err error) bool {
	m.event.Handshake = time.Since(m.start).Microseconds()
	if err != nil {
		m.finish("dial_error")
		return false
	}
	return true
}

func (m *smartMeasure) record(counter *atomic.Int64, n int, err error) {
	if n > 0 && counter.Add(int64(n)) == int64(n) && counter == &m.down {
		m.first.Store(max(1, time.Since(m.start).Microseconds()))
	}
	if err != nil && !errors.Is(err, io.EOF) && !errors.Is(err, net.ErrClosed) {
		m.failed.Store(true)
	}
}

func (m *smartMeasure) finish(status string) {
	if m.closed.Swap(true) {
		return
	}
	event := m.event
	event.Duration = time.Since(m.start).Microseconds()
	event.Up, event.Down, event.TTFB = m.up.Load(), m.down.Load(), m.first.Load()
	event.Status = status
	if m.failed.Load() {
		event.Status = "io_error"
	}
	select {
	case m.events <- event:
	default:
	}
}

type smartConn struct {
	net.Conn
	*smartMeasure
}

func (c *smartConn) Upstream() any { return c.Conn }

func (c *smartConn) Read(b []byte) (int, error) {
	n, err := c.Conn.Read(b)
	c.record(&c.down, n, err)
	return n, err
}

func (c *smartConn) Write(b []byte) (int, error) {
	n, err := c.Conn.Write(b)
	c.record(&c.up, n, err)
	return n, err
}

func (c *smartConn) Close() error { return c.closeConn(c.Conn) }

type smartPacketConn struct {
	net.PacketConn
	*smartMeasure
}

func (c *smartPacketConn) Upstream() any { return c.PacketConn }

func (c *smartPacketConn) ReadFrom(b []byte) (int, net.Addr, error) {
	n, a, err := c.PacketConn.ReadFrom(b)
	c.record(&c.down, n, err)
	return n, a, err
}

func (c *smartPacketConn) WriteTo(b []byte, a net.Addr) (int, error) {
	n, err := c.PacketConn.WriteTo(b, a)
	c.record(&c.up, n, err)
	return n, err
}

func (c *smartPacketConn) Close() error { return c.closeConn(c.PacketConn) }

func (m *smartMeasure) closeConn(c io.Closer) error {
	err := c.Close()
	if err != nil && !errors.Is(err, net.ErrClosed) {
		m.finish("close_error")
	} else {
		m.finish("ok")
	}
	return err
}
