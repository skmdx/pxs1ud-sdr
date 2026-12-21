// SPDX-License-Identifier: Apache-2.0 OR MIT
#include "stream.hpp"
#include "iq_unpack.h"
#include "native_wire.h"
#include <SoapySDR/Device.hpp>
#include <SoapySDR/Errors.h>
#include <SoapySDR/Logger.hpp>
#include <SoapySDR/Registry.hpp>
#include <algorithm>
#include <cmath>
#include <cstdlib>
#include <memory>
#include <set>
#include <stdexcept>
#include <string_view>

namespace {
using namespace SoapySDR;
using Names = std::vector<std::string>;
struct Profile {
    const char *name;
    unsigned down;
    double rate;
    int bits;
    unsigned rationalPriority;
    NativeTiming timing;
    unsigned up = 1;
};
#include "profiles.inc"
constexpr double bandwidths[] = {0, 1.8e6, 3.4e6, 5e6, 7.2e6, 10e6, 10.8e6, 11.4e6,
                                 282e3, 346e3, 392e3, 486e3};

void rx(int direction, size_t channel)
{
    if (direction != SOAPY_SDR_RX || channel != 0) throw std::invalid_argument("expected RX channel 0");
}

int rounded(double value, const Range &range)
{
    if (!std::isfinite(value) || value < range.minimum() || value > range.maximum())
        throw std::invalid_argument("value outside receiver range");
    return int(std::round(value));
}

RangeList discrete(const std::vector<double> &values)
{
    RangeList ranges;
    for (auto v : values) ranges.emplace_back(v, v);
    return ranges;
}

struct Config {
    int hz = 100000000, ppm = 0, lna = 0, mixer = 0, pga = 6, lpf = 0;
    bool agc = true, fast = false, dcRemove = false, iqBalance = false, spurFilter = false;
    std::string profile = "auto";
    double requestedRate = 12e6;
    Output output = Output::CF32;

    Profile selected() const
    {
        const Profile *best = nullptr;
        Profile rational{};
        for (const auto &p : profiles) {
            if (profile != "auto" && profile != p.name) continue;
            std::string_view name(p.name);
            if (profile == "auto" && name == (output == Output::CS8 ? "full12" : "raw12"))
                continue;
            if (p.rate == requestedRate) return p;
            if (!best || std::abs(p.rate - requestedRate) < std::abs(best->rate - requestedRate)) best = &p;
            if (!p.rationalPriority || requestedRate > p.rate) continue;
            if (rational.name && p.rationalPriority >= rational.rationalPriority) continue;
            unsigned up = unsigned(std::round(requestedRate)), down = unsigned(p.rate);
            if (!iq_decimator_ratio(&up, &down)) {
                rational = p;
                rational.down = down;
                rational.up = up;
                rational.rate = p.rate * up / down;
            }
        }
        if (!best) throw std::invalid_argument("unknown I/Q profile: " + profile);
        return rational.name ? rational : *best;
    }

    Range correctionRange() const
    {
        return {std::ceil((minHz - 0.5 - hz) * 1e6 / hz),
                std::ceil((maxHz + 0.5 - hz) * 1e6 / hz) - 1, 1};
    }

    StreamPlan plan() const
    {
        const auto &p = selected();
        return {"\"profile\":\"" + std::string(p.name) + "\",\"hz\":" + std::to_string(hz) + ",\"ppm\":" + std::to_string(ppm)
            + ",\"lna\":" + std::to_string(lna) + ",\"mixer\":" + std::to_string(mixer)
            + ",\"pga\":" + std::to_string(agc ? 0 : pga) + ",\"lpf\":" + std::to_string(lpf)
            + ",\"fast_tune\":" + (fast ? "true" : "false"), p.up, p.down, dcRemove, iqBalance, spurFilter, p.timing};
    }
};

std::string endpoint(const Kwargs &args)
{
    if (args.count("endpoint")) return args.at("endpoint");
    const char *env = std::getenv("PXS1UD_IQ_ENDPOINT");
    return env && *env ? env : "auto";
}

KwargsList find(const Kwargs &args)
{
    auto ep = endpoint(args);
    if (!args.count("driver") && !args.count("endpoint") && ep == "auto" && !native_socket_present())
        return {};
    Kwargs result(args);
    result["endpoint"] = ep;
    result["label"] = "PX-S1UD (" + ep + ")";
    return {result};
}

class Receiver final : public Device {
    const std::string address;
    mutable std::mutex control;
    Config config;
    std::unique_ptr<RxStream> stream;

    Config snapshot() const { std::lock_guard lock(control); return config; }

    template<class Edit> void change(Edit edit)
    {
        std::lock_guard lock(control);
        Config next = config;
        edit(next);
        rounded(next.ppm, next.correctionRange());
        auto plan = next.plan();
        if (stream && stream->connected()) {
            auto current = config.plan();
            if (plan.fields != current.fields || plan.up != current.up || plan.down != current.down ||
                plan.dcRemove != current.dcRemove || plan.iqBalance != current.iqBalance ||
                plan.spurFilter != current.spurFilter)
                stream->restart(plan);
        }
        config = std::move(next);
    }

    static RxStream *handle(Stream *s) { return reinterpret_cast<RxStream *>(s); }

public:
    explicit Receiver(const Kwargs &args) : address(endpoint(args))
    {
        for (auto key : {"profile", "fast_tune", "dc_remove", "iq_balance", "spur_filter"})
            if (args.count(key)) writeSetting(key, args.at(key));
    }
    std::string getDriverKey() const override { return "pxs1ud"; }
    std::string getHardwareKey() const override { return "PX-S1UD"; }
    Kwargs getHardwareInfo() const override { return {{"endpoint", address}}; }
    size_t getNumChannels(int d) const override { return d == SOAPY_SDR_RX ? 1 : 0; }

    Names getStreamFormats(int d, size_t c) const override { rx(d,c); return {"CF32", "CS16", "CS8"}; }
    std::string getNativeStreamFormat(int d, size_t c, double &scale) const override
    {
        rx(d,c);
        bool wide = snapshot().selected().bits == 12;
        scale = wide ? 32768 : 128;
        return wide ? "CS16" : "CS8";
    }
    Stream *setupStream(int d, const std::string &format, const std::vector<size_t> &channels, const Kwargs &) override
    {
        rx(d, channels.empty() ? 0 : channels.front());
        std::lock_guard lock(control);
        if (stream || channels.size() > 1) throw std::invalid_argument("only one RX stream is available");
        Output output;
        if (format == "CS8") output = Output::CS8;
        else if (format == "CS16") output = Output::CS16;
        else if (format == "CF32") output = Output::CF32;
        else throw std::invalid_argument("unsupported RX format");
        stream = std::make_unique<RxStream>(output);
        config.output = output;
        return reinterpret_cast<Stream *>(stream.get());
    }
    size_t getStreamMTU(Stream *) const override { return RxStream::mtu; }
    int activateStream(Stream *s, int flags, long long, size_t count) override
    {
        if (flags || count) return SOAPY_SDR_NOT_SUPPORTED;
        std::lock_guard lock(control);
        auto *r = handle(s);
        if (r->connected()) return SOAPY_SDR_STREAM_ERROR;
        try {
            r->open(address);
            r->start(config.plan());
            return 0;
        } catch (const std::exception &e) {
            log(SOAPY_SDR_ERROR, e.what());
            r->close();
            return SOAPY_SDR_STREAM_ERROR;
        }
    }
    int deactivateStream(Stream *s, int flags, long long) override
    {
        if (flags) return SOAPY_SDR_NOT_SUPPORTED;
        std::lock_guard lock(control);
        return handle(s)->close();
    }
    void closeStream(Stream *s) override
    {
        std::lock_guard lock(control);
        if (handle(s) != stream.get()) throw std::invalid_argument("unknown stream");
        stream.reset();
    }
    int readStream(Stream *s, void *const *buffers, size_t n, int &flags, long long &time, long timeout) override
    {
        flags = 0;
        time = 0;
        return handle(s)->read(buffers[0], n, timeout);
    }

    Names listFrequencies(int d, size_t c) const override { rx(d,c); return {"RF", "CORR"}; }
    void setFrequency(int d, size_t c, double value, const Kwargs &args) override
    {
        rx(d,c);
        change([&](Config &s){
            s.hz = rounded(value, {minHz, maxHz});
            if (args.count("CORR") && args.at("CORR") != "IGNORE")
                s.ppm = rounded(std::stod(args.at("CORR")), s.correctionRange());
        });
    }
    ArgInfoList getFrequencyArgsInfo(int d, size_t c) const override
    {
        rx(d,c);
        ArgInfo corr;
        corr.key = "CORR";
        corr.name = "Frequency correction";
        corr.units = "ppm";
        corr.type = ArgInfo::INT;
        corr.range = snapshot().correctionRange();
        return {corr};
    }
    double getFrequency(int d, size_t c) const override { rx(d,c); return snapshot().hz; }
    RangeList getFrequencyRange(int d, size_t c) const override { rx(d,c); return {{minHz, maxHz, 1}}; }
    bool hasFrequencyCorrection(int d, size_t c) const override { rx(d,c); return true; }
    void setFrequencyCorrection(int d, size_t c, double ppm) override
    {
        rx(d,c);
        change([&](Config &s){ s.ppm = rounded(ppm, s.correctionRange()); });
    }
    double getFrequencyCorrection(int d, size_t c) const override { rx(d,c); return snapshot().ppm; }
    void setFrequency(int d, size_t c, const std::string &name, double v, const Kwargs &args) override
    {
        if (name == "RF") setFrequency(d,c,v,args);
        else if (name == "CORR") setFrequencyCorrection(d,c,v);
        else throw std::invalid_argument("unknown frequency element");
    }
    double getFrequency(int d, size_t c, const std::string &name) const override
    {
        if (name == "RF") return getFrequency(d,c);
        if (name == "CORR") return getFrequencyCorrection(d,c);
        throw std::invalid_argument("unknown frequency element");
    }
    RangeList getFrequencyRange(int d, size_t c, const std::string &name) const override
    {
        rx(d,c);
        if (name == "CORR") return {snapshot().correctionRange()};
        if (name == "RF") return getFrequencyRange(d,c);
        throw std::invalid_argument("unknown frequency element");
    }

    void setSampleRate(int d, size_t c, double rate) override
    {
        rx(d,c);
        if (!std::isfinite(rate) || rate <= 0) throw std::invalid_argument("expected positive sample rate");
        change([&](Config &s){ s.requestedRate = rate; });
    }
    double getSampleRate(int d, size_t c) const override
    {
        rx(d,c);
        std::lock_guard lock(control);
        double rate = stream ? stream->rate() : 0;
        return rate ? rate : config.selected().rate;
    }
    std::vector<double> listSampleRates(int d, size_t c) const override
    {
        rx(d,c);
        auto profile = snapshot().profile;
        std::set<double> rates;
        for (auto &p : profiles)
            if (profile == "auto" || profile == p.name) rates.insert(p.rate);
        return {rates.begin(), rates.end()};
    }
    RangeList getSampleRateRange(int d, size_t c) const override { return discrete(listSampleRates(d,c)); }

    bool hasDCOffsetMode(int d, size_t c) const override { rx(d,c); return true; }
    bool getDCOffsetMode(int d, size_t c) const override { rx(d,c); return snapshot().dcRemove; }
    void setDCOffsetMode(int d, size_t c, bool automatic) override
    {
        rx(d,c);
        change([&](Config &s){ s.dcRemove = automatic; });
    }
    bool hasIQBalanceMode(int d, size_t c) const override { rx(d,c); return true; }
    bool getIQBalanceMode(int d, size_t c) const override { rx(d,c); return snapshot().iqBalance; }
    void setIQBalanceMode(int d, size_t c, bool automatic) override
    {
        rx(d,c);
        change([&](Config &s){ s.iqBalance = automatic; });
    }
    bool hasGainMode(int d, size_t c) const override { rx(d,c); return true; }
    bool getGainMode(int d, size_t c) const override { rx(d,c); return snapshot().agc; }
    void setGainMode(int d, size_t c, bool agc) override { rx(d,c); change([&](Config &s){ s.agc = agc; }); }
    Names listGains(int d, size_t c) const override { rx(d,c); return {"LNA", "MIXER", "PGA"}; }
    Range getGainRange(int d, size_t c) const override { rx(d,c); return {0, 41.5, 0.5}; }
    Range getGainRange(int d, size_t c, const std::string &name) const override
    {
        rx(d,c);
        if (name == "LNA") return {0, 5, 1};
        if (name == "MIXER") return {0, 7, 1};
        if (name == "PGA") return {6, 89, 1};
        throw std::invalid_argument("unknown gain element");
    }
    void setGain(int d, size_t c, const std::string &name, double v) override
    {
        int code = rounded(v, getGainRange(d,c,name));
        change([&](Config &s){
            if (name == "LNA") s.lna = code;
            else if (name == "MIXER") s.mixer = code;
            else { s.pga = code; s.agc = false; }
        });
    }
    double getGain(int d, size_t c, const std::string &name) const override
    {
        rx(d,c);
        auto s = snapshot();
        if (name == "LNA") return s.lna;
        if (name == "MIXER") return s.mixer;
        if (name == "PGA") return s.pga;
        throw std::invalid_argument("unknown gain element");
    }
    void setGain(int d, size_t c, double v) override { setGain(d,c,"PGA", 6 + 2*v); }
    double getGain(int d, size_t c) const override { return (getGain(d,c,"PGA") - 6) / 2; }

    void setBandwidth(int d, size_t c, double bw) override
    {
        rx(d,c);
        if (!std::isfinite(bw) || bw < 0) throw std::invalid_argument("invalid bandwidth");
        auto first = std::begin(bandwidths);
        auto nearest = std::min_element(first + (bw > 0), std::end(bandwidths),
            [bw](double a, double b){ return std::abs(a-bw) < std::abs(b-bw); });
        change([&](Config &s){ s.lpf = int(nearest - first); });
    }
    double getBandwidth(int d, size_t c) const override { rx(d,c); return bandwidths[snapshot().lpf]; }
    std::vector<double> listBandwidths(int d, size_t c) const override
    {
        rx(d,c);
        std::vector<double> values(std::begin(bandwidths), std::end(bandwidths));
        std::sort(values.begin(), values.end());
        return values;
    }
    RangeList getBandwidthRange(int d, size_t c) const override { return discrete(listBandwidths(d,c)); }

    ArgInfoList getSettingInfo() const override
    {
        ArgInfo profile, fast;
        profile.key = "profile";
        profile.name = "I/Q profile";
        profile.type = ArgInfo::STRING;
        profile.value = "auto";
        profile.options = {"auto"};
        profile.optionNames = {"auto"};
        for (const auto &p : profiles) {
            if (profile.options.back() == p.name) continue;
            profile.options.emplace_back(p.name);
            profile.optionNames.push_back(profile.options.back() + " (" + std::to_string(p.bits) + " bit)");
        }
        fast.key = "fast_tune";
        fast.name = "Fast tune";
        fast.type = ArgInfo::BOOL;
        fast.value = "false";
        ArgInfo dc;
        dc.key = "dc_remove";
        dc.name = "Remove I/Q DC offset";
        dc.type = ArgInfo::BOOL;
        dc.value = "false";
        ArgInfo balance;
        balance.key = "iq_balance";
        balance.name = "Automatic I/Q balance";
        balance.type = ArgInfo::BOOL;
        balance.value = "false";
        ArgInfo spur;
        spur.key = "spur_filter";
        spur.name = "Suppress clock and USB spurs";
        spur.type = ArgInfo::BOOL;
        spur.value = "false";
        return {profile, fast, dc, balance, spur};
    }
    void writeSetting(const std::string &key, const std::string &value) override
    {
        change([&](Config &s){
            if (key == "profile") s.profile = value;
            else if (value != "true" && value != "false") throw std::invalid_argument("expected true or false");
            else if (key == "fast_tune") s.fast = value == "true";
            else if (key == "dc_remove") s.dcRemove = value == "true";
            else if (key == "iq_balance") s.iqBalance = value == "true";
            else if (key == "spur_filter") s.spurFilter = value == "true";
            else throw std::invalid_argument("unknown receiver setting or value");
        });
    }
    std::string readSetting(const std::string &key) const override
    {
        auto s = snapshot();
        if (key == "profile") return s.profile;
        if (key == "fast_tune") return s.fast ? "true" : "false";
        if (key == "dc_remove") return s.dcRemove ? "true" : "false";
        if (key == "iq_balance") return s.iqBalance ? "true" : "false";
        if (key == "spur_filter") return s.spurFilter ? "true" : "false";
        throw std::invalid_argument("unknown receiver setting");
    }
};

Registry registration("pxs1ud", find, [](const Kwargs &args) -> Device * { return new Receiver(args); },
                      SOAPY_SDR_ABI_VERSION);
}
