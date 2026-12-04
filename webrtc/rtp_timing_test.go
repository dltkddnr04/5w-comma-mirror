package webrtcmirror

import (
	"math"
	"testing"
	"time"
)

func TestRTPTimelineRejectsSkewAndStaleWithoutPoisoningClock(t *testing.T) {
	now := time.Now()
	initial := uint32(math.MaxUint32 - 1500)
	base := AccessUnit{Profile: Primary, SourceEpoch: "a", ClockDomain: string(ClockBoottime),
		Timestamp: time.Second, Keyframe: true, queuedAt: now}
	var clock rtpTimeline
	want := func(unit AccessUnit, ready time.Time, timestamp uint32) {
		t.Helper()
		if got, ok := clock.next(unit, ready, initial); !ok || got != timestamp {
			t.Fatalf("timestamp %d ok=%v, want %d", got, ok, timestamp)
		}
	}
	reject := func(unit AccessUnit, ready time.Time) {
		t.Helper()
		if got, ok := clock.next(unit, ready, initial); ok {
			t.Fatalf("unexpected RTP timestamp %d", got)
		}
	}
	want(base, now, initial)
	advance := func(offset time.Duration, idr bool) AccessUnit {
		unit := base
		unit.Timestamp += offset
		unit.queuedAt = now.Add(offset)
		unit.Keyframe = idr
		return unit
	}
	first := advance(37*time.Millisecond, false)
	want(first, first.queuedAt, initial+3330)
	future := advance(2*time.Second, false)
	reject(future, first.queuedAt) // invalid sender queue time
	future.queuedAt = now.Add(50 * time.Millisecond)
	reject(future, future.queuedAt) // capture clock jump
	picture := advance(91*time.Millisecond, false)
	reject(picture, picture.queuedAt) // dependent picture after rejection
	picture.Keyframe = true
	want(picture, picture.queuedAt, initial+8190)
	stale := advance(150*time.Millisecond, true)
	reject(stale, stale.queuedAt.Add(maxQueuedFrameAge+time.Nanosecond))
	restart := advance(300*time.Millisecond, false)
	restart.SourceEpoch = "b"
	restart.Timestamp = time.Millisecond
	reject(restart, restart.queuedAt)
	restart.Keyframe = true
	want(restart, restart.queuedAt, initial+8190+4500)
	long := restart
	long.Keyframe = false
	long.Timestamp += 3 * time.Second
	long.queuedAt = long.queuedAt.Add(3 * time.Second)
	reject(long, long.queuedAt)
	long.Keyframe = true
	want(long, long.queuedAt, initial+8190+9000)
}

func TestBrokerClockJumpDoesNotPoisonRecovery(t *testing.T) {
	broker := NewBroker()
	sub, err := broker.Subscribe("ui", Primary)
	if err != nil {
		t.Fatal(err)
	}
	defer sub.Close()
	unit := testIDR()
	unit.SourceEpoch, unit.ClockDomain = "epoch", string(ClockMonotonic)
	publish := func() {
		t.Helper()
		if err := broker.Publish(unit); err != nil {
			t.Fatal(err)
		}
	}
	publish()
	<-sub.queue
	unit.Timestamp += 2 * time.Second
	publish()
	if len(sub.queue) != 0 {
		t.Fatal("future timestamp reached the subscriber")
	}
	unit.Timestamp = time.Second + 25*time.Millisecond
	unit.Keyframe = false
	unit.Payload = annexB([]byte{0x41, 1})
	publish()
	if len(sub.queue) != 0 {
		t.Fatal("dependent frame reached subscriber after clock discontinuity")
	}
	unit.Keyframe, unit.Payload = true, testIDR().Payload
	publish()
	if len(sub.queue) != 1 {
		t.Fatal("good IDR did not restore the subscriber")
	}
}
