package webrtcmirror

import (
	"encoding/binary"
	"encoding/hex"
	"errors"
	"fmt"
	"strconv"
	"strings"

	"github.com/pion/sdp/v3"
)

var negotiatedH264ProfileLevelID = [3]byte{0x42, 0xe0, 0x1f}
var h264ConstrainedBaselineLevel32 = [3]byte{0x42, 0xe0, 0x20}

// matchesNegotiatedH264Profile validates the legacy/default Level 3.1 SPS.
// Mode-specific sends use matchesNegotiatedH264ProfileID; encoder controls
// are not evidence of the resulting bitstream profile.
func matchesNegotiatedH264Profile(nals [][]byte) bool {
	return matchesNegotiatedH264ProfileID(nals, negotiatedH264ProfileLevelID)
}

func matchesNegotiatedH264ProfileID(nals [][]byte, profileLevelID [3]byte) bool {
	if !supportedH264ProfileLevelID(profileLevelID) {
		return false
	}
	foundSPS := false
	for _, nal := range nals {
		if len(nal) == 0 || nal[0]&0x1f != 7 {
			continue
		}
		// RFC 6184 Table 5 defines profile_idc=42/profile-iop=x1xx0000 as
		// Constrained Baseline. Every SPS must match: a decoder can select
		// a parameter set other than the first one.
		if len(nal) < 4 || nal[1] != profileLevelID[0] ||
			(nal[2]&0x4f) != (profileLevelID[1]&0x4f) || nal[3] != profileLevelID[2] {
			return false
		}
		foundSPS = true
	}
	return foundSPS
}

func matchesSupportedH264Profile(nals [][]byte) bool {
	var selected [3]byte
	found := false
	for _, nal := range nals {
		if len(nal) == 0 || nal[0]&0x1f != 7 {
			continue
		}
		if len(nal) < 4 {
			return false
		}
		id := [3]byte{nal[1], nal[2], nal[3]}
		if !supportedH264ProfileLevelID(id) || (found && id[2] != selected[2]) {
			return false
		}
		selected, found = id, true
	}
	return found
}

func supportedH264ProfileLevelID(value [3]byte) bool {
	return value[0] == negotiatedH264ProfileLevelID[0] &&
		(value[1]&0x4f) == (negotiatedH264ProfileLevelID[1]&0x4f) &&
		(value[2] == negotiatedH264ProfileLevelID[2] || value[2] == h264ConstrainedBaselineLevel32[2])
}

func profileLevelForFeedOffer(feed string, profile Profile, offered [][3]byte) ([3]byte, error) {
	// A road-primary offer advertises the receiving decoder's capability. The
	// source is independently constrained by its actual SPS before delivery:
	// smaller modes may remain Level 3.1, while the sender emits Level 3.2 only
	// for its exact 1344x760@20 mode. UI, secondary, and Driver remain Level 3.1.
	roadPrimary := (feed == "wide" || feed == "narrow") && profile == Primary
	has31, has32 := false, false
	for _, level := range offered {
		switch level {
		case negotiatedH264ProfileLevelID:
			has31 = true
		case h264ConstrainedBaselineLevel32:
			has32 = true
		default:
			return [3]byte{}, errors.New("unsupported offered H.264 profile-level-id")
		}
	}
	if roadPrimary && has32 {
		return h264ConstrainedBaselineLevel32, nil
	}
	if has31 {
		return negotiatedH264ProfileLevelID, nil
	}
	return [3]byte{}, errors.New("offer lacks the required constrained-baseline level for this feed")
}

func negotiatedH264SDPFmtpLine(level [3]byte) string {
	return "level-asymmetry-allowed=1;packetization-mode=1;profile-level-id=" +
		hex.EncodeToString(level[:])
}

// negotiatedH264ProfileLevels parses the actual generated answer, requiring
// every active video m-line to select exactly one supported H.264 mode.
func negotiatedH264ProfileLevels(answer string) ([][3]byte, error) {
	var parsed sdp.SessionDescription
	if err := parsed.UnmarshalString(answer); err != nil {
		return nil, fmt.Errorf("invalid negotiated SDP: %w", err)
	}
	var levels [][3]byte
	for _, media := range parsed.MediaDescriptions {
		if media.MediaName.Media != "video" {
			continue
		}
		id, err := negotiatedH264ProfileLevelsForMedia(media)
		if err != nil {
			return nil, err
		}
		levels = append(levels, id...)
	}
	if len(levels) == 0 {
		return nil, errors.New("H.264 answer has no active video m-lines")
	}
	return levels, nil
}

func h264ProfileLevelsForMedia(media *sdp.MediaDescription, direction string, tolerateOtherOfferCodecs bool) ([][3]byte, error) {
	if media == nil || media.MediaName.Media != "video" || media.MediaName.Port.Value == 0 {
		return nil, errors.New("video m-line was rejected during H.264 negotiation")
	}
	if _, ok := media.Attribute(direction); !ok {
		return nil, fmt.Errorf("video m-line is not %s", direction)
	}
	payloads := make(map[string]bool)
	for _, format := range media.MediaName.Formats {
		payloads[format] = true
	}
	h264Payloads := make([]string, 0, 2)
	for _, attr := range media.Attributes {
		if attr.Key != "rtpmap" {
			continue
		}
		fields := strings.Fields(attr.Value)
		if len(fields) != 2 || !payloads[fields[0]] {
			continue
		}
		codec := strings.Split(fields[1], "/")
		if len(codec) == 2 && strings.EqualFold(codec[0], "H264") && codec[1] == "90000" {
			h264Payloads = append(h264Payloads, fields[0])
		}
	}
	if len(h264Payloads) == 0 || (!tolerateOtherOfferCodecs && len(h264Payloads) > 2) {
		return nil, errors.New("video answer must select one or two supported H.264/90000 payloads")
	}
	levels := make([][3]byte, 0, min(len(h264Payloads), 2))
	seenProfiles := make(map[[3]byte]bool, len(h264Payloads))
	for _, payload := range h264Payloads {
		var fmtp string
		found := false
		for _, attr := range media.Attributes {
			if attr.Key != "fmtp" {
				continue
			}
			fields := strings.Fields(attr.Value)
			if len(fields) >= 2 && fields[0] == payload {
				if found {
					return nil, errors.New("duplicate H.264 fmtp parameters")
				}
				fmtp = strings.Join(fields[1:], " ")
				found = true
			}
		}
		if !found {
			if tolerateOtherOfferCodecs {
				continue
			}
			return nil, errors.New("H.264 answer omitted fmtp parameters")
		}
		params, err := parseFMTPParameters(fmtp)
		if err != nil && !tolerateOtherOfferCodecs {
			return nil, err
		}
		if err != nil || params["packetization-mode"] != "1" {
			if tolerateOtherOfferCodecs {
				continue
			}
			return nil, errors.New("H.264 answer selected unsupported packetization-mode")
		}
		id, err := parseH264ProfileLevelID(params["profile-level-id"])
		if err != nil || !supportedH264ProfileLevelID(id) {
			if tolerateOtherOfferCodecs {
				continue
			}
			return nil, errors.New("H.264 answer selected unsupported profile-level-id")
		}
		if seenProfiles[id] {
			if tolerateOtherOfferCodecs {
				continue
			}
			return nil, errors.New("H.264 answer selected unsupported or duplicate profile-level-id")
		}
		if tolerateOtherOfferCodecs && len(levels) == 2 {
			return nil, errors.New("offer contains more than two supported H.264 profile levels")
		}
		seenProfiles[id] = true
		levels = append(levels, id)
	}
	if len(levels) == 0 {
		return nil, errors.New("offer has no supported Constrained Baseline H.264/90000 payload")
	}
	return levels, nil
}

func negotiatedH264ProfileLevelsForMedia(media *sdp.MediaDescription) ([][3]byte, error) {
	return h264ProfileLevelsForMedia(media, "sendonly", false)
}

func offeredH264ProfileLevelsForMedia(media *sdp.MediaDescription) ([][3]byte, error) {
	// Offers can contain many unrelated H.264 profiles and packetization modes.
	// Ignore those alternatives but retain only our exact supported subset.
	return h264ProfileLevelsForMedia(media, "recvonly", true)
}

// offeredH264ProfileLevels binds decoder capabilities to canonical feed order.
// Ambiguous, inactive, non-receiving, or extra video m-lines fail closed.
func offeredH264ProfileLevels(offer string, feeds []requestFeed) ([][3]byte, error) {
	var parsed sdp.SessionDescription
	if err := parsed.UnmarshalString(offer); err != nil {
		return nil, fmt.Errorf("invalid offered SDP: %w", err)
	}
	media := make([]*sdp.MediaDescription, 0, len(feeds))
	for _, section := range parsed.MediaDescriptions {
		if section.MediaName.Media == "video" {
			media = append(media, section)
		}
	}
	if len(media) != len(feeds) {
		return nil, errors.New("offer video m-lines do not match requested canonical feeds")
	}
	levels := make([][3]byte, len(feeds))
	mids := make(map[string]struct{}, len(media))
	for i, section := range media {
		mid, ok := section.Attribute("mid")
		if !ok || strings.TrimSpace(mid) == "" {
			return nil, errors.New("offered video m-line omitted its MID")
		}
		if _, duplicate := mids[mid]; duplicate {
			return nil, errors.New("offered video m-lines have duplicate MIDs")
		}
		mids[mid] = struct{}{}
		offered, err := offeredH264ProfileLevelsForMedia(section)
		if err != nil {
			return nil, err
		}
		selected, err := profileLevelForFeedOffer(feeds[i].ID, feeds[i].Profile, offered)
		if err != nil {
			return nil, fmt.Errorf("feed %s: %w", feeds[i].ID, err)
		}
		levels[i] = selected
	}
	return levels, nil
}

func validateNegotiatedH264SDP(answer string) error {
	_, err := negotiatedH264ProfileLevels(answer)
	return err
}

func validateH264ConfigForAnswer(config []byte, answer string) error {
	levels, err := negotiatedH264ProfileLevels(answer)
	if err != nil {
		return err
	}
	nals, err := parseNALs(config)
	if err != nil || !containsType(nals, 7) || !containsType(nals, 8) {
		return errors.New("codec config must contain valid SPS and PPS")
	}
	for _, level := range levels {
		if !matchesH264SourceWithinLevel(nals, level) {
			return errors.New("sender SPS does not match negotiated H.264 profile-level-id")
		}
	}
	return nil
}

func validateH264AnswerForFeeds(answer string, feeds []requestFeed, expectedLevels [][3]byte) error {
	if len(expectedLevels) != len(feeds) {
		return errors.New("H.264 answer expectations do not match requested feeds")
	}
	var parsed sdp.SessionDescription
	if err := parsed.UnmarshalString(answer); err != nil {
		return fmt.Errorf("invalid negotiated SDP: %w", err)
	}
	seen := make(map[string]bool, len(feeds))
	for _, media := range parsed.MediaDescriptions {
		if media.MediaName.Media != "video" {
			continue
		}
		msid, ok := media.Attribute("msid")
		parts := strings.Fields(msid)
		if !ok || len(parts) != 2 || parts[0] != "comma-mirror" {
			return errors.New("H.264 answer omitted the authenticated feed identity")
		}
		feedID := parts[1]
		var request *requestFeed
		for i := range feeds {
			if feeds[i].ID == feedID {
				request = &feeds[i]
				break
			}
		}
		if request == nil || seen[feedID] {
			return errors.New("H.264 answer has an unknown or duplicate feed identity")
		}
		index := -1
		for i := range feeds {
			if feeds[i].ID == request.ID {
				index = i
				break
			}
		}
		if index < 0 || !supportedH264ProfileLevelID(expectedLevels[index]) {
			return errors.New("H.264 answer expectation is invalid")
		}
		level := expectedLevels[index]
		levels, err := negotiatedH264ProfileLevelsForMedia(media)
		matched := false
		for _, selected := range levels {
			matched = matched || selected == level
		}
		if err != nil || len(levels) != 1 || !matched {
			return errors.New("H.264 answer level does not match the feed's output mode")
		}
		seen[feedID] = true
	}
	if len(seen) != len(feeds) {
		return errors.New("H.264 answer did not bind every requested feed")
	}
	return nil
}

// A negotiated Level 3.2 receiver can also decode a lower Level 3.1 source.
// The reverse is never permitted.
func matchesH264SourceWithinLevel(nals [][]byte, negotiated [3]byte) bool {
	if matchesNegotiatedH264ProfileID(nals, negotiated) {
		return true
	}
	return negotiated == h264ConstrainedBaselineLevel32 &&
		matchesNegotiatedH264ProfileID(nals, negotiatedH264ProfileLevelID)
}

func parseH264ProfileLevelID(value string) ([3]byte, error) {
	var id [3]byte
	if len(value) != 6 {
		return id, errors.New("profile-level-id must be six hex digits")
	}
	decoded, err := hex.DecodeString(value)
	if err != nil || len(decoded) != len(id) {
		return id, errors.New("invalid profile-level-id")
	}
	copy(id[:], decoded)
	return id, nil
}

func parseFMTPParameters(value string) (map[string]string, error) {
	params := make(map[string]string)
	for _, item := range strings.Split(value, ";") {
		key, value, ok := strings.Cut(strings.TrimSpace(item), "=")
		if !ok || key == "" || value == "" {
			return nil, errors.New("malformed H.264 fmtp parameter")
		}
		key = strings.ToLower(strings.TrimSpace(key))
		value = strings.ToLower(strings.TrimSpace(value))
		if _, exists := params[key]; exists {
			return nil, errors.New("duplicate H.264 fmtp parameter")
		}
		params[key] = value
	}
	if _, err := strconv.ParseUint(params["packetization-mode"], 10, 8); err != nil {
		return nil, errors.New("invalid H.264 packetization-mode")
	}
	return params, nil
}

const (
	maxAccessUnitBytes  = 8 << 20 // parser safety cap for standalone parsing
	maxCodecConfigBytes = 64 << 10
	maxPayloadBytes     = 1 << 20
)

func parseNALs(data []byte) ([][]byte, error) {
	if len(data) == 0 || len(data) > maxAccessUnitBytes {
		return nil, errors.New("empty or oversized H.264 data")
	}
	if start := startCodeAt(data, 0); start > 0 {
		return parseAnnexB(data)
	}
	return parseLengthPrefixed(data)
}

func startCodeAt(data []byte, i int) int {
	if i+3 <= len(data) && data[i] == 0 && data[i+1] == 0 && data[i+2] == 1 {
		return 3
	}
	if i+4 <= len(data) && data[i] == 0 && data[i+1] == 0 && data[i+2] == 0 && data[i+3] == 1 {
		return 4
	}
	return 0
}

func parseAnnexB(data []byte) ([][]byte, error) {
	var out [][]byte
	for i := 0; i < len(data); {
		code := startCodeAt(data, i)
		if code == 0 {
			if data[i] == 0 {
				i++
				continue
			}
			return nil, errors.New("invalid Annex-B prefix")
		}
		begin := i + code
		end := begin
		for end < len(data) && startCodeAt(data, end) == 0 {
			end++
		}
		for end > begin && data[end-1] == 0 {
			end--
		}
		if end <= begin {
			return nil, errors.New("empty H.264 NAL")
		}
		out = append(out, data[begin:end])
		i = begin + (end - begin)
		// Find the next start code without treating payload bytes as a NAL prefix.
		for i < len(data) && startCodeAt(data, i) == 0 {
			i++
		}
	}
	if len(out) == 0 {
		return nil, errors.New("no H.264 NALs")
	}
	return out, nil
}

func parseLengthPrefixed(data []byte) ([][]byte, error) {
	var out [][]byte
	for off := 0; off < len(data); {
		if len(data)-off < 4 {
			return nil, errors.New("truncated H.264 NAL length")
		}
		n := int(binary.BigEndian.Uint32(data[off : off+4]))
		off += 4
		if n < 1 || n > len(data)-off {
			return nil, errors.New("invalid H.264 NAL length")
		}
		out = append(out, data[off:off+n])
		off += n
	}
	if len(out) == 0 {
		return nil, errors.New("no H.264 NALs")
	}
	return out, nil
}

func containsType(nals [][]byte, want byte) bool {
	for _, nal := range nals {
		if len(nal) > 0 && nal[0]&0x1f == want {
			return true
		}
	}
	return false
}
