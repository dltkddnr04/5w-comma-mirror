#include <rtc/rtc.hpp>
#include <chrono>
#include <future>
#include <iostream>
#include <mutex>

int main() {
    try {
        rtc::Configuration config;
        config.bindAddress = "127.0.0.1";
        std::promise<void> gathered;
        std::promise<rtc::binary> decodedInput;
        std::once_flag received;
        rtc::PeerConnection peer(config);
        peer.onGatheringStateChange([&](rtc::PeerConnection::GatheringState state) {
            if (state == rtc::PeerConnection::GatheringState::Complete) gathered.set_value();
        });
        rtc::Description::Video video("0", rtc::Description::Direction::RecvOnly);
        video.addH264Codec(102, "level-asymmetry-allowed=1;packetization-mode=1;profile-level-id=42e01f");
        auto track = peer.addTrack(video);
        track->setMediaHandler(std::make_shared<rtc::H264RtpDepacketizer>());
        track->onFrame([&](rtc::binary frame, rtc::FrameInfo) {
            std::call_once(received, [&] { decodedInput.set_value(std::move(frame)); });
        });
        peer.setLocalDescription();
        if (gathered.get_future().wait_for(std::chrono::seconds(5)) != std::future_status::ready)
            throw std::runtime_error("ICE gathering timed out");
        std::cout << std::string(*peer.localDescription()) << "\nEND_OFFER" << std::endl;
        std::string answer, line;
        while (std::getline(std::cin, line) && line != "END_ANSWER") answer += line + "\n";
        peer.setRemoteDescription(rtc::Description(answer, "answer"));
        auto frame = decodedInput.get_future();
        if (frame.wait_for(std::chrono::seconds(10)) != std::future_status::ready)
            throw std::runtime_error("no H.264 access unit received");
        auto bytes = frame.get();
        if (bytes.empty()) throw std::runtime_error("empty access unit");
        std::cout.write(reinterpret_cast<const char *>(bytes.data()), bytes.size());
        peer.close();
    } catch (const std::exception &error) {
        std::cerr << error.what() << '\n';
        return 1;
    }
}
