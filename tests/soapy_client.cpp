// SPDX-License-Identifier: Apache-2.0 OR MIT
#include <SoapySDR/Device.hpp>
#include <SoapySDR/Errors.h>
#include <algorithm>
#include <array>
#include <cstdint>
#include <iostream>
#include <memory>
#include <stdexcept>
#include <string>

using namespace SoapySDR;
constexpr int rx = SOAPY_SDR_RX;
void check(bool pass, const char *message)
{
    if (!pass) throw std::runtime_error(message);
}

void samples(Device &d, Stream *s, const std::string &output, int format)
{
    constexpr int narrow[] = {-128, 127, -1, 0, 17, -38, 1, -2};
    constexpr int wide[] = {-2048, 2047, -1, 0, 271, -609, 17, -18};
    int flags = 0;
    long long time = 0;
    for (size_t i = 0; i < 8; ++i) {
        int16_t shorts[2];
        int8_t bytes[2];
        float floats[2];
        void *buffer = output == "CS16" ? static_cast<void *>(shorts) :
                       output == "CF32" ? static_cast<void *>(floats) : static_cast<void *>(bytes);
        check(d.readStream(s, &buffer, 1, flags, time, 1000000) == 1, "short sample read");
        for (int lane = 0; lane < 2; ++lane) {
            auto index = (2*i + lane) % 8;
            int value = format == 4 ? wide[index] * 16 : narrow[index] * 256;
            if (output == "CS16") check(shorts[lane] == value, "CS16 lane");
            if (output == "CS8") check(bytes[lane] == int8_t(uint16_t(value) >> 8), "CS8 lane");
            if (output == "CF32") check(floats[lane] == value / 32768.0f, "CF32 lane");
        }
    }
    float spare[2];
    void *buffer = spare;
    check(d.readStream(s, &buffer, 1, flags, time, 1000) == SOAPY_SDR_TIMEOUT, "active timeout");
}

void controls(Device &d)
{
    d.setFrequency(rx, 0, 80100000);
    d.setFrequencyCorrection(rx, 0, -17);
    d.setGain(rx, 0, "LNA", 5);
    d.setGain(rx, 0, "MIXER", 7);
    d.setGain(rx, 0, 10.5);
    check(d.getGain(rx, 0, "PGA") == 27 && d.getGain(rx, 0) == 10.5, "overall gain");
    d.setGainMode(rx, 0, true);
    d.setGainMode(rx, 0, false);
    d.setGain(rx, 0, "PGA", 89);
    constexpr double widths[] = {1.8e6, 3.4e6, 5e6, 7.2e6, 10e6, 10.8e6, 11.4e6, 282e3, 346e3, 392e3, 486e3, 0};
    auto ranges = d.getBandwidthRange(rx, 0);
    auto listed = d.listBandwidths(rx, 0);
    for (auto bw : widths) {
        check(std::count(listed.begin(), listed.end(), bw) == 1, "listed bandwidth");
        check(std::any_of(ranges.begin(), ranges.end(), [bw](Range r){
            return r.minimum() == bw && r.maximum() == bw;
        }), "bandwidth range");
        d.setBandwidth(rx, 0, bw);
        check(d.getBandwidth(rx, 0) == bw, "LPF readback");
    }
    d.writeSetting("fast_tune", "true");
    d.setSampleRate(rx, 0, 14800000);
    d.setSampleRate(rx, 0, 16266667);
    d.setSampleRate(rx, 0, 19466667);
    d.setSampleRate(rx, 0, 6000000);
    d.writeSetting("profile", "stride");
    d.setSampleRate(rx, 0, 4000000);
    d.setSampleRate(rx, 0, 3000000);
    d.writeSetting("profile", "full12");
    check(d.readSetting("profile") == "full12" && d.readSetting("fast_tune") == "true", "setting readback");
    check(d.getFrequency(rx, 0) == 80100000 && d.getFrequency(rx, 0, "CORR") == -17, "RF/CORR readback");
}

int main(int argc, char **argv) try
{
    if (argc != 5) throw std::invalid_argument("expected mode, endpoint, output, format");
    std::string mode(argv[1]), output(argv[3]);
    Kwargs args{{"driver", "pxs1ud"}};
    if (*argv[2]) args["endpoint"] = argv[2];
    if (mode == "find") {
        auto all = Device::enumerate();
        check(std::any_of(all.begin(), all.end(), [](const Kwargs &k){return k.at("driver") == "pxs1ud";}),
              "local socket discovery");
    }
    check(!Device::enumerate(args).empty(), "explicit discovery");
    int format = std::stoi(argv[4]);
    if (mode == "samples") args["profile"] = format == 4 ? "full12" : "raw12";
    std::unique_ptr<Device, void(*)(Device*)> dev(Device::make(args), Device::unmake);
    check(dev && dev->getDriverKey() == "pxs1ud", "module load");
    auto &d = *dev;
    auto *s = d.setupStream(rx, output);
    if (mode == "find") { d.closeStream(s); return 0; }
    double scale;
    bool wide = mode == "samples" ? format == 4 : output != "CS8";
    check(d.getNativeStreamFormat(rx, 0, scale) == (wide ? "CS16" : "CS8") && scale == (wide ? 32768 : 128),
          "native format/scale");
    std::array<float, 2> spare{};
    void *buffer = spare.data();
    int flags = 0;
    long long time = 0;
    auto read = [&](long us){ return d.readStream(s, &buffer, 1, flags, time, us); };
    check(read(1000) == SOAPY_SDR_TIMEOUT, "inactive timeout");
    check(d.activateStream(s) == 0, "activation failed");
    if (mode == "samples") {
        check(d.getSampleRate(rx, 0) == 35000000.0 / 3, "effective sample rate");
        samples(d, s, output, format);
    } else if (mode == "controls") {
        controls(d);
        check(read(1000000) == 1 && spare[0] == 0.5f, "stale samples after retune");
    } else if (mode == "failed-retune") {
        try { d.setFrequency(rx, 0, 90100000); }
        catch (const std::runtime_error &) {
            check(read(1000000) == SOAPY_SDR_STREAM_ERROR, "failure after rejected retune");
            check(d.getFrequency(rx, 0) == 100000000, "rejected settings applied");
            d.closeStream(s);
            return 0;
        }
        throw std::runtime_error("accepted rejected retune");
    } else {
        std::string ack;
        std::getline(std::cin, ack); // Server has finished producing the test event.
        if (mode == "ring") {
            check(read(1000000) == SOAPY_SDR_OVERFLOW && read(1000000) == 1, "ring overflow/recovery");
        } else {
            if (mode != "preempted") check(read(1000000) == SOAPY_SDR_OVERFLOW, "server overrun");
            check(read(1000000) == SOAPY_SDR_STREAM_ERROR, "terminal stream error");
            try { d.setFrequency(rx, 0, 90100000); }
            catch (const std::runtime_error &) { d.closeStream(s); return 0; }
            throw std::runtime_error("retuned a failed stream");
        }
    }
    check(d.deactivateStream(s) == 0, "deactivation");
    check(read(1000) == SOAPY_SDR_TIMEOUT, "post-deactivation timeout");
    d.closeStream(s);
    return 0;
} catch (const std::exception &e) {
    std::cerr << e.what() << '\n';
    return 1;
}
