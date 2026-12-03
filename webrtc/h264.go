package webrtcmirror

import (
	"encoding/binary"
	"errors"
)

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
