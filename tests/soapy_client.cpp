// SPDX-License-Identifier: Apache-2.0 OR MIT
#include <SoapySDR/Device.hpp>
#include <SoapySDR/Errors.h>
#include <algorithm>
#include <array>
#include <chrono>
#include <cmath>
#include <complex>
#include <cstdint>
#include <iostream>
#include <memory>
#include <stdexcept>
#include <string>
#include <vector>

using namespace SoapySDR;
constexpr int rx = SOAPY_SDR_RX;
void check(bool pass, const char *message)
{
    if (!pass) throw std::runtime_error(message);
}

// Compare all formats in left-aligned CS16 units (exactly representable in float).
using IQ = std::array<float, 2>;

IQ sample(Device &d, Stream *s, const std::string &output)
{
    int flags = 0;
    long long time = 0;
    int16_t shorts[2];
    int8_t bytes[2];
    IQ floats;
    void *buffer = output == "CS16" ? static_cast<void *>(shorts) :
                   output == "CF32" ? static_cast<void *>(floats.data()) : static_cast<void *>(bytes);
    check(d.readStream(s, &buffer, 1, flags, time, 1000000) == 1, "short sample read");
    if (output == "CS16") return {float(shorts[0]), float(shorts[1])};
    if (output == "CS8") return {bytes[0] * 256.f, bytes[1] * 256.f};
    return {floats[0] * 32768, floats[1] * 32768};
}

void drained(Device &d, Stream *s)
{
    IQ spare;
    void *buffer = spare.data();
    int flags = 0;
    long long time = 0;
    check(d.readStream(s, &buffer, 1, flags, time, 1000) == SOAPY_SDR_TIMEOUT, "extra output sample");
}

void samples(Device &d, Stream *s, const std::string &output, int format)
{
    constexpr int narrow[] = {-128, 127, -1, 0, 17, -38, 1, -2};
    constexpr int wide[] = {-2048, 2047, -1, 0, 271, -609, 17, -18};
    for (size_t i = 0; i < 8; ++i) {
        auto iq = sample(d, s, output);
        for (int lane = 0; lane < 2; ++lane) {
            auto index = (2*i + lane) % 8;
            int value = format == 2 ? wide[index] * 16 : narrow[index] * 256;
            if (output == "CS8") value = int8_t(uint16_t(value) >> 8) * 256;
            check(iq[lane] == value, "unfiltered lane");
        }
    }
    drained(d, s);
}

template<class T>
void batches(Device &d, Stream *s, T scale)
{
    constexpr size_t batch = 131072;
    std::vector<T> lanes(2 * (batch + 1));
    void *buffer = lanes.data();
    int flags = 0;
    long long time = 0;
    auto read = [&](size_t n, long us){ return d.readStream(s, &buffer, n, flags, time, us); };
    check(read(0, 0) == 0, "zero count");
    check(read(batch+1, 5000000) == int(batch), "multi-frame read at batch threshold");
    std::cout << "batch" << std::endl;
    constexpr size_t ringSamples = 8 * 1024 * 1024;
    for (size_t j = 0; j < ringSamples / batch - 2; ++j)
        check(read(batch, 1000000) == int(batch), "full batch");
    check(read(batch-4, 1000000) == int(batch-4), "position ring head");
    check(read(8, 1000000) == 8, "short read across ring end");
    for (int j = 0; j < 16; ++j) check(lanes[j] == (j+1)*scale, "wrapped lane");
    auto start = std::chrono::steady_clock::now();
    check(read(8, 20000) == 4, "partial batch at timeout");
    check(std::chrono::steady_clock::now() - start >= std::chrono::milliseconds(20), "early partial batch");
    for (int j = 0; j < 8; ++j) check(lanes[j] == (j+17)*scale, "partial lane");
    check(read(8, 1000) == SOAPY_SDR_TIMEOUT, "empty batch at timeout");
}

void decimation(Device &d, Stream *s, const std::string &output, int format, int factor, double rate)
{
    auto capture = [&] {
        double expectedRate = format == 2 ? rate : 35000000.0 / 3 / factor;
        check(d.getSampleRate(rx, 0) == expectedRate, "effective FIR rate");
        std::vector<IQ> result;
        for (int i = 0; i < 2100; i += factor) result.push_back(sample(d, s, output));
        drained(d, s);
        return result;
    };
    const auto single = capture();
    const auto peak = std::max_element(single.begin(), single.begin() + 900 / factor);
    check(peak - single.begin() == 360 / factor + 28, "FIR impulse phase");
    const float hi = format == 2 && output != "CS8" ? 32752 : 32512;
    check(single.at(900 / factor + 57) == IQ{hi, -32768}, "FIR positive DC");
    check(single.at(1500 / factor + 57) == IQ{-32768, hi}, "FIR negative DC");
    float limit = output == "CS8" ? 32512 : 32767;
    check(std::find(single.begin(), single.end(), IQ{limit, -32768}) != single.end(), "positive overshoot");
    check(std::find(single.begin(), single.end(), IQ{-32768, limit}) != single.end(), "negative overshoot");
    d.setFrequency(rx, 0, 1090000000);
    check(single == capture(), "FIR history or phase changed with frame boundaries or retune");
}

void tone(Device &d, Stream *s, int rate)
{
    check(d.getSampleRate(rx, 0) == rate, "active rational rate");
    std::vector<std::complex<float>> samples(6400LL * rate / 2400000);
    void *buffer = samples.data();
    int flags = 0;
    long long time = 0;
    check(d.readStream(s, &buffer, samples.size(), flags, time, 1000000) == int(samples.size()),
          "resampled tone length");
    drained(d, s);
    // The FIR has settled by output 64. Check every phase against the input tone.
    std::complex<double> first = samples[64];
    check(std::abs(std::abs(first) - 0.5) < 0.001, "tone amplitude");
    for (size_t i = 65; i < samples.size(); ++i) {
        auto expected = first * std::polar(1.0, (i - 64)*2*std::acos(-1.0)*37500/rate);
        check(std::abs(std::complex<double>(samples[i]) - expected) < 0.001, "tone frequency or phase");
    }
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
    d.setSampleRate(rx, 0, 20000000);
    d.setSampleRate(rx, 0, 13600000);
    d.setSampleRate(rx, 0, 6000000);
    d.writeSetting("profile", "full2p4");
    d.setSampleRate(rx, 0, 2400000);
    d.writeSetting("profile", "full12");
    d.setSampleRate(rx, 0, 12000000);
    check(d.readSetting("profile") == "full12" && d.readSetting("fast_tune") == "true", "setting readback");
    check(d.getFrequency(rx, 0) == 80100000 && d.getFrequency(rx, 0, "CORR") == -17, "RF/CORR readback");
}

int main(int argc, char **argv) try
{
    if (argc < 5) throw std::invalid_argument("expected mode, endpoint, output, format");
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
    if (mode == "batches") args["profile"] = "raw12";
    if (mode == "spur") {
        args["profile"] = format == 2 ? "full1p05" : "raw14";
        args["spur_filter"] = "true";
    }
    if (mode == "balance") {
        args["profile"] = "full2p4";
        args["iq_balance"] = "true";
    }
    if (mode == "dc") {
        args["profile"] = "full12";
        args["dc_remove"] = "true";
    }
    if (mode == "samples" || mode == "decimate") {
        check(argc == (mode == "samples" ? 7 : 8), "expected profile and rate, plus factor for decimation");
        args["profile"] = argv[5];
    }
    if (mode == "rates") args["profile"] = output;
    std::unique_ptr<Device, void(*)(Device*)> dev(Device::make(args), Device::unmake);
    check(dev && dev->getDriverKey() == "pxs1ud", "module load");
    auto &d = *dev;
    check(d.hasDCOffsetMode(rx, 0) && d.getDCOffsetMode(rx, 0) == (mode == "dc"), "DC mode");
    check(d.hasIQBalanceMode(rx, 0) && d.getIQBalanceMode(rx, 0) == (mode == "balance"), "I/Q balance mode");
    check(d.readSetting("spur_filter") == (mode == "spur" ? "true" : "false"), "spur filter setting");
    if (mode == "spur") {
        auto info = d.getSettingInfo();
        check(std::any_of(info.begin(), info.end(), [](const ArgInfo &s) {
            return s.key == "spur_filter" && s.type == ArgInfo::BOOL && s.value == "false";
        }), "spur filter setting metadata");
        d.setSampleRate(rx, 0, format == 2 ? 1050000 : 14800000);
        if (format == 2) {
            d.setFrequency(rx, 0, 424900000);
            d.setFrequencyCorrection(rx, 0, 235);
        }
    }
    if (mode == "balance") d.setSampleRate(rx, 0, 2400000);
    if (mode == "rates") {
        auto info = d.getSettingInfo();
        auto profile = std::find_if(info.begin(), info.end(), [](const ArgInfo &s){ return s.key == "profile"; });
        check(profile != info.end() && std::count(profile->options.begin(), profile->options.end(), output) == 1,
              "profile setting option");
        check(profile->options.size() == profile->optionNames.size() &&
              std::count(profile->optionNames.begin(), profile->optionNames.end(), "full13 (12 bit)") == 1,
              "lossless profile label");
        auto rates = d.listSampleRates(rx, 0);
        auto ranges = d.getSampleRateRange(rx, 0);
        check(ranges.size() == rates.size(), "sample rate range count");
        for (size_t i = 0; i < rates.size(); ++i) {
            check(ranges[i].minimum() == rates[i] && ranges[i].maximum() == rates[i], "discrete rate range");
            std::cout << std::lround(rates[i]) << '\n';
        }
        return 0;
    }
    if (mode == "samples" || mode == "decimate") d.setSampleRate(rx, 0, std::stod(argv[6]));
    if (mode == "tone") {
        d.setSampleRate(rx, 0, 1050000);
        d.writeSetting("profile", "fir4");
        check(d.getSampleRate(rx, 0) == 1050000, "forced fir4 rational rate");
        d.writeSetting("profile", "raw12");
        check(d.getSampleRate(rx, 0) == 12000000, "forced raw12 fallback");
        d.writeSetting("profile", "auto");
        d.setSampleRate(rx, 0, 2390000);
        check(d.getSampleRate(rx, 0) == 2400000, "unrepresentable rate");
        for (int rate : {210000, 420000, 840000, 2100000, 1024000, 2048000, 2625000, 1050000}) {
            d.setSampleRate(rx, 0, rate);
            check(d.getSampleRate(rx, 0) == rate, "inactive rational rate");
        }
    }
    auto *s = d.setupStream(rx, output);
    if (mode == "find") { d.closeStream(s); return 0; }
    double scale;
    bool forced = mode == "samples" || mode == "decimate" || mode == "batches" || mode == "dc" || mode == "balance";
    bool wide = (forced || mode == "spur") ? format == 2 : output != "CS8";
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
        double requested = std::stod(argv[6]);
        double expectedRate = requested <= 2.4e6 || requested == 13600000 ? requested : 35000000.0 / 3;
        check(d.getSampleRate(rx, 0) == expectedRate, "effective sample rate");
        samples(d, s, output, format);
    } else if (mode == "tone") {
        tone(d, s, 1050000);
        d.setSampleRate(rx, 0, 1350000); // Switch to 9/16 from the 2.4 Msps source.
        tone(d, s, 1350000);
        d.setSampleRate(rx, 0, 210000);
        tone(d, s, 210000);
    } else if (mode == "batches") {
        if (output == "CS8") batches(d, s, int8_t(1));
        else if (output == "CS16") batches(d, s, int16_t(256));
        else batches(d, s, 1.f / 128);
    } else if (mode == "decimate") {
        decimation(d, s, output, format, std::stoi(argv[7]), std::stod(argv[6]));
        d.closeStream(s); // dump1090 closes its active stream directly.
        return 0;
    } else if (mode == "spur" && format == 2) {
        constexpr int count = 1792 * 120;
        for (int i = 0; i < count - 512; ++i) sample(d, s, output);
        for (int i = 0; i < 512; ++i) {
            auto v = sample(d, s, output);
            if (output == "CS8") check(v == IQ{512, -512}, "spur filter CS8 rounding");
            else check(std::abs(v[0]-496) < 160 && std::abs(v[1]+496) < 160, "PLL2 suppression and DC");
        }
        drained(d, s);
    } else if (mode == "spur") {
        for (int run = 0; run < 3; ++run) {
            if (run) d.writeSetting("spur_filter", run == 1 ? "false" : "true");
            for (int i = 0; i < 3 * 156; ++i) {
                float raw = i % 156 < 78 ? 40 : -32;
                float value = run == 1 || i < 156 ? raw : 4;
                check(sample(d, s, output) == IQ{value * 256, -9 * 256}, "bank filter restart");
            }
        }
    } else if (mode == "balance") {
        for (int i = 0; i < 120000; ++i) sample(d, s, output);
        check(sample(d, s, output) == IQ{16384, 0}, "corrected I");
        check(sample(d, s, output) == IQ{0, 16384}, "corrected Q");
        d.setIQBalanceMode(rx, 0, false);
        check(d.readSetting("iq_balance") == "false", "balance disabled");
        check(sample(d, s, output) == IQ{17408, 512}, "original I/Q");
        d.writeSetting("iq_balance", "true");
        check(d.getIQBalanceMode(rx, 0), "balance enabled");
        check(sample(d, s, output) == IQ{17408, 512}, "balance reset");
    } else if (mode == "dc") {
        check(sample(d, s, output) == IQ{0, 0}, "constant DC");
        check(sample(d, s, output) == (output == "CS8" ? IQ{0,0} : IQ{48,-48}), "DC output rounding");
        d.setDCOffsetMode(rx, 0, false);
        check(d.readSetting("dc_remove") == "false", "DC disabled");
        check(sample(d, s, output) == IQ{-16384, 16384}, "uncorrected output");
        d.writeSetting("dc_remove", "true");
        check(d.getDCOffsetMode(rx, 0), "DC enabled");
        check(sample(d, s, output) == IQ{0, 0}, "DC reset");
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
            check(read(1000000) == SOAPY_SDR_OVERFLOW, "ring overflow");
            // Frames already sent can still overflow the ring while the reader drains them.
            int result;
            do { result = read(1000000); } while (result == SOAPY_SDR_OVERFLOW);
            check(result == 1, "ring overflow recovery");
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
