package option

import "github.com/sagernet/sing/common/json/badoption"

type SmartOutboundOptions struct {
	Outbounds        []string           `json:"outbounds" reference:"outbound"`
	StickyTTL        badoption.Duration `json:"sticky_ttl,omitempty"`
	ControllerAddr   string             `json:"controller_addr"`
	FallbackOutbound string             `json:"fallback_outbound,omitempty" reference:"outbound"`
	SampleRate       *float64           `json:"sample_rate,omitempty"`
}

type SelectorOutboundOptions struct {
	Outbounds                 []string `json:"outbounds" reference:"outbound"`
	Default                   string   `json:"default,omitempty" reference:"outbound"`
	InterruptExistConnections bool     `json:"interrupt_exist_connections,omitempty"`
}

type URLTestOutboundOptions struct {
	Outbounds                 []string           `json:"outbounds" reference:"outbound"`
	URL                       string             `json:"url,omitempty"`
	Interval                  badoption.Duration `json:"interval,omitempty"`
	Tolerance                 uint16             `json:"tolerance,omitempty"`
	IdleTimeout               badoption.Duration `json:"idle_timeout,omitempty"`
	InterruptExistConnections bool               `json:"interrupt_exist_connections,omitempty"`
}
