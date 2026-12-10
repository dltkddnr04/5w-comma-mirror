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

// matchesNegotiatedH264Profile validates the SPS bytes against the exact
// profile-level-id advertised by the receive-only clients. An encoder's
// requested controls are not evidence of its resulting bitstream profile.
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

func supportedH264ProfileLevelID(value [3]byte) bool {
	return value[0] == negotiatedH264ProfileLevelID[0] &&
		(value[1]&0x4f) == (negotiatedH264ProfileLevelID[1]&0x4f) &&
		value[2] == negotiatedH264ProfileLevelID[2]
}

func negotiatedH264SDPFmtpLine() string {
	return "level-asymmetry-allowed=1;packetization-mode=1;profile-level-id=" +
		hex.EncodeToString(negotiatedH264ProfileLevelID[:])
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
		if media.MediaName.Port.Value == 0 {
			return nil, errors.New("video m-line was rejected during H.264 negotiation")
		}
		if _, ok := media.Attribute("sendonly"); !ok {
			return nil, errors.New("video answer is not sendonly")
		}
		payloads := make(map[string]bool)
		for _, format := range media.MediaName.Formats {
			payloads[format] = true
		}
		h264Payloads := make([]string, 0, 1)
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
		if len(h264Payloads) != 1 {
			return nil, errors.New("video answer must select one H.264/90000 payload")
		}
		var fmtp string
		found := false
		for _, attr := range media.Attributes {
			if attr.Key != "fmtp" {
				continue
			}
			fields := strings.Fields(attr.Value)
			if len(fields) >= 2 && fields[0] == h264Payloads[0] {
				if found {
					return nil, errors.New("duplicate H.264 fmtp parameters")
				}
				fmtp = strings.Join(fields[1:], " ")
				found = true
			}
		}
		if !found {
			return nil, errors.New("H.264 answer omitted fmtp parameters")
		}
		params, err := parseFMTPParameters(fmtp)
		if err != nil {
			return nil, err
		}
		if params["packetization-mode"] != "1" {
			return nil, errors.New("H.264 answer selected unsupported packetization-mode")
		}
		id, err := parseH264ProfileLevelID(params["profile-level-id"])
		if err != nil || !supportedH264ProfileLevelID(id) {
			return nil, errors.New("H.264 answer selected unsupported profile-level-id")
		}
		levels = append(levels, id)
	}
	if len(levels) == 0 {
		return nil, errors.New("H.264 answer has no active video m-lines")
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
		if !matchesNegotiatedH264ProfileID(nals, level) {
			return errors.New("sender SPS does not match negotiated H.264 profile-level-id")
		}
	}
	return nil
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
