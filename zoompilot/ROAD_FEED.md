# Road-camera adapter evidence

## Decision

No VisionIPC road-camera adapter is enabled or included in this preview. The
pinned source shows how the UI renders camera buffers, but it does not provide
enough evidence to prove that a separate consumer can safely acquire, retain,
and release those buffers without consuming reader slots or interacting with
the camera encoder. The UI-only framebuffer capture remains the available
preview source.

## Verified in the pinned renderer revision

The source inspected is `zoompilot/zoompilot` commit
`62258a0d7ca1cbcf2267013bf2f77319fddb3ba0`.

- [`cameraview.py`](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/openpilot/selfdrive/ui/onroad/cameraview.py)
  creates one persistent `VisionIpcClient` per stream and explicitly says to
  reuse clients because destroying one does not reclaim its message-queue
  reader slot. Its render method polls `recv(timeout_ms=0)`, retains a
  `VisionBuf`, and passes the buffer's NV12 data directly to `rl.cpu.nv12`.
  This establishes the UI's same-thread rendering use, not an independent
  consumer's buffer lifetime or slot budget.
- [`encoderd.cc`](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/openpilot/system/loggerd/encoderd.cc)
  reads the road stream with a `VisionIpcClient`; on comma hardware it selects
  `V4LEncoder`. The same file creates a separate `JpegEncoder` only for the
  configured thumbnail path.
- [`v4l_encoder.cc`](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/openpilot/system/loggerd/encoder/v4l_encoder.cc)
  opens the Qualcomm V4L2 encoder device, issues format/control/buffer/stream
  ioctls, and enqueues the incoming `VisionBuf` pointer. It is not a passive
  JPEG API and must not be instantiated or reconfigured by the mirror.
- [`v4l_encoder.h`](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/openpilot/system/loggerd/encoder/v4l_encoder.h)
  exposes that encoder's input format and callbacks, but not an independent
  safe reader or a read-only JPEG request interface.
- [`camera_common.cc`](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/openpilot/system/camerad/cameras/camera_common.cc)
  shows camerad publishing camera buffers through `VisionIpcServer`.

## Missing source evidence

The pinned repository does not expose the `msgq/visionipc` implementation via
GitHub file contents. Fetch attempts for the client and buffer files
(`visionipc_client.{h,cc}`, `visionbuf.h`, and the Python binding) returned
404. As a result, the exact `recv()` ownership/release rules, reader-slot
limits, and cross-thread/process guarantees are unavailable for this commit.
The UI example alone cannot establish those contracts.

## Scope held back

Without those contracts, adding another `VisionIpcClient` could consume a
non-reclaimable reader slot, and retaining or copying a received buffer outside
the verified UI render path could race camerad's reuse. Starting another V4L2
encoder could change camera hardware resource use. No cabin/driver stream is
read or exposed. No touch, UI-state, vehicle-control, Panda, or CAN path is
added. Revisit the adapter only after the matching `msgq/visionipc` source and
device-side resource behavior are inspectable and tested.
