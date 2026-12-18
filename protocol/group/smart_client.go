package group

import (
	"bufio"
	"context"
	"crypto/rand"
	"encoding/json"
	"net"
	"time"
)

// PolicyUpdate is immutable after publication. Each line replaces the entire policy.
type PolicyUpdate struct {
	FeatureWeights map[string]map[string]float64 `json:"feature_weights"`
	ContextBuckets map[string]string             `json:"context_buckets"`
	Epsilon        float64                       `json:"epsilon"`
}

func (s *Smart) run(ctx context.Context) {
	dialer := net.Dialer{Timeout: 3 * time.Second}
	delay := 250 * time.Millisecond
	for ctx.Err() == nil {
		conn, err := dialer.DialContext(ctx, s.transport, s.address)
		if err == nil {
			started := time.Now()
			s.session(ctx, conn)
			s.policy.Store(nil)
			if time.Since(started) >= 5*time.Second {
				delay = 250 * time.Millisecond
			}
		}
		select {
		case <-ctx.Done():
			return
		case <-time.After(delay):
		}
		delay = min(2*delay, 30*time.Second)
	}
}

func (s *Smart) session(ctx context.Context, conn net.Conn) {
	done := make(chan struct{})
	go func() {
		defer close(done)
		scanner := bufio.NewScanner(conn)
		scanner.Buffer(nil, 1<<20)
		for {
			// A silent controller should fail over just like a closed socket.
			conn.SetReadDeadline(time.Now().Add(20 * time.Second))
			if !scanner.Scan() {
				return
			}
			var p PolicyUpdate
			if json.Unmarshal(scanner.Bytes(), &p) != nil || p.FeatureWeights == nil || p.ContextBuckets == nil || p.Epsilon < 0 || p.Epsilon > 1 {
				continue
			}
			s.policy.Store(&p)
		}
	}()
	defer func() { conn.Close(); <-done }()
	encoder := json.NewEncoder(conn)
	for {
		select {
		case <-ctx.Done():
			return
		case <-done:
			return
		case event := <-s.events:
			event.ID = rand.Text()
			conn.SetWriteDeadline(time.Now().Add(2 * time.Second))
			if encoder.Encode(event) != nil {
				return
			}
		}
	}
}
