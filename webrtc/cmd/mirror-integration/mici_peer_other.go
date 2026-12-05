//go:build !linux && !darwin

package main

import (
	"errors"
	"net"
	"os"
)

func peerUID(*net.UnixConn) (uint32, error) {
	return 0, errors.New("peer credentials unsupported on this platform")
}
func fileOwnerUID(os.FileInfo) int { return -1 }
