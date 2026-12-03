# ADR 0002 — Read-only multiview compatibility transport

> **Status update:** This was the M1 transport exploration. Its proposed JPEG
> software-validation path is not the M2 source architecture and is not the
> selected next-generation transport. The already released single-feed JPEG
> preview remains legacy. M2 adds no JPEG fallback. See [ADR 0003](0003-read-only-source-adapters.md).

## Source constraints

The pinned ZoomPilot renderer supplies a bottom-up RGBA CPU buffer, as evidenced by its recording path and vertical flip. The comma four path uses vblank for render pacing. Capture reads that final render and copies only during mirror demand. Keep the camera and UI producers under ZoomPilot control. [Pinned renderer](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/openpilot/system/ui/lib/application.py)

The existing V4L2 encoder configures H.264 and HEVC on Qualcomm VIDC and queues VisionBuf memory through USERPTR. This establishes an upstream implementation, while spare encoder sessions, DMA-BUF import, zero-copy and coexistence with recording require measurements on the target device. Existing webrtcd creates camera tracks alongside bitrate, keyframe and message handlers. Its session and control behavior needs separate review before reuse as a read-only multi-viewer transport. [Pinned encoder](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/openpilot/system/loggerd/encoder/v4l_encoder.cc) · [Pinned WebRTC daemon](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/openpilot/system/webrtc/webrtcd.py)

The cabin dialog changes driver-view parameters, clears distraction state, adjusts a device timer and publishes to selfdriveState. Keep it outside the mirroring process. The driver slot remains private pending a side-effect-free, timestamp-aligned visualization and an explicit access policy. [Pinned cabin dialog](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/openpilot/selfdrive/ui/mici/onroad/cabin_camera_dialog.py)

## Candidate structures

| Structure | Resource and switching implications |
| --- | --- |
| Four independent encoded streams | Stable feed identities and independent decoder recovery. Four simultaneous decoder sessions and potentially four encoder sessions require target validation. |
| Main plus secondary atlas | Two decoder sessions per viewer. A single shared atlas works when clients agree on the main feed. Independent selections need multiple atlas variants or a fixed atlas, plus timestamp and layout generation metadata. |
| Single composite stream | Small decoder count. Layout changes require source-side composition and make quality policy and independent selections harder to share across viewers. |

Keep transport selection pending until the actual source adapters can be connected to a sender and decoder. The software-validation plan in this paragraph is superseded: synthetic fixture rendering may verify layout contracts, but it cannot establish real source capture, hardware decode, or end-to-end latency. API availability alone does not establish simultaneous decode capacity, hardware use or end-to-end latency. [Android MediaCodec](https://developer.android.com/reference/android/media/MediaCodec)

The pinned renderer polls input through raylib and reads touch positions in widget processing. That path does not expose an action-level authorization boundary. Maintain read-only operation while reliable vehicle state, safe UI action boundaries and an authenticated input path are unavailable. The build provides no input injection or PAKE endpoint. Hardware Acceptance includes active capture, safe coexistence with recording and driver monitoring, and OEM safety screen priority. [Pinned input handling](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/openpilot/system/ui/lib/application.py#L158)
