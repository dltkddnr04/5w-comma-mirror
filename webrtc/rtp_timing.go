package webrtcmirror

import (
	"errors"
	"strings"
	"time"

	"github.com/pion/rtp"
	"github.com/pion/rtp/codecs"
	"github.com/pion/webrtc/v4"
)

const (
	videoRTPClock = 90000
	// A subscribe/transport stall cannot turn the decoder queue into replay.
	maxQueuedFrameAge = 250 * time.Millisecond
	// Compare deltas only: the two monotonic clock origins need not agree.
	maxSourceSkew    = 400 * time.Millisecond
	maxContinuousGap = time.Second
)

type rtpTimeline struct {
	started, needsIDR bool
	epoch, clock      string
	first, last       time.Duration
	firstArrival      time.Time
	base, sent        uint32
}

func nominalFrameInterval(profile Profile) time.Duration {
	if profile == Secondary {
		return time.Second / 5
	}
	return time.Second / 20
}

func rtpTicks(interval time.Duration) uint32 {
	seconds, remainder := interval/time.Second, interval%time.Second
	return uint32(uint64(seconds)*videoRTPClock + uint64(remainder)*videoRTPClock/uint64(time.Second))
}

func captureClockInWindow(captured, arrival time.Duration) bool {
	return captured >= 0 && arrival >= 0 && captured-arrival <= maxSourceSkew &&
		arrival-captured <= maxSourceSkew
}

func (t *rtpTimeline) next(unit AccessUnit, now time.Time, initial uint32) (uint32, bool) {
	arrival := unit.queuedAt
	if arrival.IsZero() {
		arrival = now
	}
	if age := now.Sub(arrival); age < 0 || age > maxQueuedFrameAge {
		t.needsIDR = true
		return 0, false
	}
	if t.needsIDR && !unit.Keyframe {
		return 0, false
	}
	stamped := unit.SourceEpoch != ""
	if stamped && (unit.Timestamp <= 0 ||
		(unit.ClockDomain != string(ClockMonotonic) && unit.ClockDomain != string(ClockBoottime))) {
		t.needsIDR = true
		return 0, false
	}
	reset := !t.started || t.epoch != unit.SourceEpoch
	if reset && (!unit.Keyframe || (t.epoch != "" && !stamped)) {
		t.needsIDR = true
		return 0, false
	}
	step := rtpTicks(nominalFrameInterval(unit.Profile))
	if !reset && stamped {
		if unit.ClockDomain != t.clock || unit.Timestamp <= t.last {
			t.needsIDR = true
			return 0, false
		}
		elapsed := unit.Timestamp - t.first
		received := arrival.Sub(t.firstArrival)
		if !captureClockInWindow(elapsed, received) ||
			rtpTicks(elapsed) == rtpTicks(t.last-t.first) {
			t.needsIDR = true
			return 0, false
		}
		if unit.Timestamp-t.last > maxContinuousGap {
			if !unit.Keyframe {
				t.needsIDR = true
				return 0, false
			}
			reset = true
		}
	}

	if reset {
		t.base = initial
		if t.started {
			t.base = t.sent + step
		}
		t.started, t.epoch, t.clock = true, unit.SourceEpoch, unit.ClockDomain
		t.first, t.firstArrival, t.sent = unit.Timestamp, arrival, t.base
	} else if stamped {
		// Derive the offset from the epoch anchor. Rounding each interval
		// separately would lose fractional 90 kHz ticks.
		t.sent = t.base + rtpTicks(unit.Timestamp-t.first)
	} else {
		t.sent += step
	}
	t.last, t.needsIDR = unit.Timestamp, false
	return t.sent, true
}

type videoRTPTrack struct {
	*webrtc.TrackLocalStaticRTP
	packetizer   rtp.Packetizer
	timeline     rtpTimeline
	profileLevel [3]byte
}

type exactCodecTrackContext struct {
	webrtc.TrackLocalContext
	codecs []webrtc.RTPCodecParameters
}

func (c exactCodecTrackContext) CodecParameters() []webrtc.RTPCodecParameters { return c.codecs }

// Bind narrows Pion's sender context to this feed's exact H.264 mode. Pion's
// default TrackLocalStaticRTP fuzzy match can bind Level 3.2 media to the
// first equivalent Level 3.1 payload when level asymmetry is enabled.
func (v *videoRTPTrack) Bind(context webrtc.TrackLocalContext) (webrtc.RTPCodecParameters, error) {
	var selected []webrtc.RTPCodecParameters
	for _, codec := range context.CodecParameters() {
		if !strings.EqualFold(codec.MimeType, webrtc.MimeTypeH264) || codec.ClockRate != videoRTPClock {
			continue
		}
		params, err := parseFMTPParameters(codec.SDPFmtpLine)
		if err != nil || params["packetization-mode"] != "1" {
			continue
		}
		level, err := parseH264ProfileLevelID(params["profile-level-id"])
		if err == nil && level == v.profileLevel {
			selected = append(selected, codec)
		}
	}
	if len(selected) != 1 {
		return webrtc.RTPCodecParameters{}, webrtc.ErrUnsupportedCodec
	}
	// Pion's track context carries the offerer's dynamic PT, while its answer
	// emits the PT selected from this server's MediaEngine preferences. Keep the
	// RTP writer on that answer PT; otherwise an exact profile match can still
	// send packets on a PT absent from the answer's m-line.
	selected[0].PayloadType = h264CodecParameters(v.profileLevel).PayloadType
	return v.TrackLocalStaticRTP.Bind(exactCodecTrackContext{TrackLocalContext: context, codecs: selected})
}

func newVideoRTPTrack(codec webrtc.RTPCodecCapability, feed string) (*videoRTPTrack, error) {
	params, err := parseFMTPParameters(codec.SDPFmtpLine)
	if err != nil || params["packetization-mode"] != "1" {
		return nil, errors.New("video track requires packetized H.264 profile parameters")
	}
	profileLevel, err := parseH264ProfileLevelID(params["profile-level-id"])
	if err != nil || !supportedH264ProfileLevelID(profileLevel) {
		return nil, errors.New("video track H.264 profile-level-id is unsupported")
	}
	track, err := webrtc.NewTrackLocalStaticRTP(codec, feed, "comma-mirror")
	if err != nil {
		return nil, err
	}
	// Let Pion choose randomized RTP sequence and timestamp origins. Pion's
	// bound track still supplies the negotiated SSRC and payload type.
	packetizer := rtp.NewPacketizerWithOptions(1200, &codecs.H264Payloader{},
		rtp.NewRandomSequencer(), videoRTPClock)
	return &videoRTPTrack{TrackLocalStaticRTP: track, packetizer: packetizer, profileLevel: profileLevel}, nil
}

func (v *videoRTPTrack) writeUnit(unit AccessUnit) error {
	timestamp, ok := v.timeline.next(unit, time.Now(), 0)
	if !ok {
		return nil
	}
	packets := v.packetizer.Packetize(toAnnexB(unit), 0)
	for _, packet := range packets {
		// Packetize with zero duration keeps Pion's randomized origin
		// constant. Apply the independent capture-clock offset to each fragment.
		packet.Timestamp += timestamp
		if err := v.WriteRTP(packet); err != nil {
			v.timeline.needsIDR = true
			return err
		}
	}
	return nil
}
