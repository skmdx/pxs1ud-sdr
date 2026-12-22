// SPDX-License-Identifier: Apache-2.0 OR MIT
#include <SoapySDR/Device.hpp>
#include <SoapySDR/Errors.hpp>
#include <SoapySDR/Formats.hpp>
#include <SoapySDR/Types.hpp>

#include <algorithm>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <iomanip>
#include <set>
#include <sstream>
#include <stdexcept>
#include <string>
#include <vector>

#define EXPORT extern "C" __attribute__((visibility("default")))

namespace {

enum class StreamFormat { CF32, CS16, CS8 };

struct Handle {
    SoapySDR::Device *dev = nullptr;
    SoapySDR::Stream *stream = nullptr;
    StreamFormat format = StreamFormat::CF32;
    size_t mtu = 16384;
    std::vector<uint8_t> scratch;
};

void set_err(char *err, size_t err_len, const char *msg)
{
    if (!err || !err_len) return;
    std::snprintf(err, err_len, "%s", msg ? msg : "unknown SoapySDR error");
}

char *dup_string(const std::string &s)
{
    auto *out = static_cast<char *>(std::malloc(s.size() + 1));
    if (!out) return nullptr;
    std::memcpy(out, s.data(), s.size() + 1);
    return out;
}

void json_str(std::ostringstream &os, const std::string &s)
{
    os << '"';
    for (unsigned char c : s) {
        switch (c) {
        case '"': os << "\\\""; break;
        case '\\': os << "\\\\"; break;
        case '\b': os << "\\b"; break;
        case '\f': os << "\\f"; break;
        case '\n': os << "\\n"; break;
        case '\r': os << "\\r"; break;
        case '\t': os << "\\t"; break;
        default:
            if (c < 0x20) {
                char buf[8];
                std::snprintf(buf, sizeof(buf), "\\u%04x", c);
                os << buf;
            } else {
                os << static_cast<char>(c);
            }
        }
    }
    os << '"';
}

void json_num(std::ostringstream &os, double v)
{
    if (!std::isfinite(v)) {
        os << "null";
        return;
    }
    os << std::setprecision(15) << v;
}

void json_range(std::ostringstream &os, const SoapySDR::Range &r)
{
    os << '[';
    json_num(os, r.minimum());
    os << ',';
    json_num(os, r.maximum());
    os << ',';
    json_num(os, r.step());
    os << ']';
}

void json_kwargs(std::ostringstream &os, const SoapySDR::Kwargs &kw)
{
    os << '{';
    bool first = true;
    for (const auto &kv : kw) {
        if (!first) os << ',';
        first = false;
        json_str(os, kv.first);
        os << ':';
        json_str(os, kv.second);
    }
    os << '}';
}

const char *arg_type_name(SoapySDR::ArgInfo::Type t)
{
    switch (t) {
    case SoapySDR::ArgInfo::BOOL: return "bool";
    case SoapySDR::ArgInfo::INT: return "int";
    case SoapySDR::ArgInfo::FLOAT: return "float";
    case SoapySDR::ArgInfo::STRING: return "string";
    default: return "string";
    }
}

void json_arginfo(std::ostringstream &os, const SoapySDR::ArgInfo &info, const std::string &value)
{
    os << "{\"key\":";
    json_str(os, info.key);
    os << ",\"name\":";
    json_str(os, info.name.empty() ? info.key : info.name);
    os << ",\"description\":";
    json_str(os, info.description);
    os << ",\"type\":";
    json_str(os, arg_type_name(info.type));
    os << ",\"value\":";
    json_str(os, value);
    os << ",\"options\":[";
    for (size_t i = 0; i < info.options.size(); i++) {
        if (i) os << ',';
        json_str(os, info.options[i]);
    }
    os << "],\"option_names\":[";
    for (size_t i = 0; i < info.optionNames.size(); i++) {
        if (i) os << ',';
        json_str(os, info.optionNames[i]);
    }
    os << "]}";
}

} // namespace

struct pxs1ud_soapy : Handle {};

EXPORT void pxs1ud_soapy_free(void *ptr)
{
    std::free(ptr);
}

EXPORT char *pxs1ud_soapy_enumerate(const char *args_str, char *err, size_t err_len)
{
    try {
        auto list = SoapySDR::Device::enumerate(args_str ? args_str : "");
        std::ostringstream os;
        os << '[';
        for (size_t i = 0; i < list.size(); i++) {
            if (i) os << ',';
            json_kwargs(os, list[i]);
        }
        os << ']';
        return dup_string(os.str());
    } catch (const std::exception &e) {
        set_err(err, err_len, e.what());
        return nullptr;
    }
}

EXPORT pxs1ud_soapy *pxs1ud_soapy_open(const char *args_str, char *err, size_t err_len)
{
    try {
        SoapySDR::Device *dev = SoapySDR::Device::make(args_str ? args_str : "");
        if (!dev) {
            set_err(err, err_len, "SoapySDR::Device::make returned null");
            return nullptr;
        }
        if (dev->getNumChannels(SOAPY_SDR_RX) < 1) {
            SoapySDR::Device::unmake(dev);
            set_err(err, err_len, "SoapySDR device has no RX channels");
            return nullptr;
        }
        auto *h = new pxs1ud_soapy();
        h->dev = dev;
        return h;
    } catch (const std::exception &e) {
        set_err(err, err_len, e.what());
        return nullptr;
    }
}

EXPORT int pxs1ud_soapy_stop_stream(pxs1ud_soapy *h, char *err, size_t err_len)
{
    if (!h || !h->dev || !h->stream) return 0;
    try {
        h->dev->deactivateStream(h->stream, 0, 0);
        h->dev->closeStream(h->stream);
        h->stream = nullptr;
        h->scratch.clear();
        return 0;
    } catch (const std::exception &e) {
        h->stream = nullptr;
        set_err(err, err_len, e.what());
        return -1;
    }
}

EXPORT void pxs1ud_soapy_close(pxs1ud_soapy *h)
{
    if (!h) return;
    if (h->dev) {
        if (h->stream) {
            try {
                h->dev->deactivateStream(h->stream, 0, 0);
                h->dev->closeStream(h->stream);
            } catch (...) {
            }
            h->stream = nullptr;
        }
        try {
            SoapySDR::Device::unmake(h->dev);
        } catch (...) {
        }
        h->dev = nullptr;
    }
    delete h;
}

EXPORT char *pxs1ud_soapy_info(pxs1ud_soapy *h, char *err, size_t err_len)
{
    if (!h || !h->dev) {
        set_err(err, err_len, "device is closed");
        return nullptr;
    }
    try {
        auto *d = h->dev;
        std::ostringstream os;
        os << "{\"driver_key\":";
        json_str(os, d->getDriverKey());
        os << ",\"hardware_key\":";
        json_str(os, d->getHardwareKey());
        os << ",\"hardware_info\":";
        json_kwargs(os, d->getHardwareInfo());

        os << ",\"freq_ranges\":[";
        auto franges = d->getFrequencyRange(SOAPY_SDR_RX, 0);
        for (size_t i = 0; i < franges.size(); i++) {
            if (i) os << ',';
            json_range(os, franges[i]);
        }
        os << ']';

        std::set<double> rate_set;
        auto rranges = d->getSampleRateRange(SOAPY_SDR_RX, 0);
        os << ",\"sample_rate_ranges\":[";
        for (size_t i = 0; i < rranges.size(); i++) {
            if (i) os << ',';
            json_range(os, rranges[i]);
            if (rranges[i].minimum() > 0 && rranges[i].minimum() == rranges[i].maximum())
                rate_set.insert(rranges[i].minimum());
        }
        os << ']';
        for (double r : d->listSampleRates(SOAPY_SDR_RX, 0)) {
            if (std::isfinite(r) && r > 0) rate_set.insert(r);
        }
        os << ",\"sample_rates\":[";
        bool first = true;
        for (double r : rate_set) {
            if (!first) os << ',';
            first = false;
            json_num(os, r);
        }
        os << ']';

        std::set<double> bw_set;
        for (const auto &r : d->getBandwidthRange(SOAPY_SDR_RX, 0)) {
            if (r.minimum() > 0 && r.minimum() == r.maximum()) bw_set.insert(r.minimum());
        }
        for (double b : d->listBandwidths(SOAPY_SDR_RX, 0)) {
            if (std::isfinite(b) && b > 0) bw_set.insert(b);
        }
        os << ",\"bandwidths\":[";
        first = true;
        for (double b : bw_set) {
            if (!first) os << ',';
            first = false;
            json_num(os, b);
        }
        os << ']';

        bool has_gm = d->hasGainMode(SOAPY_SDR_RX, 0);
        bool gm = false;
        if (has_gm) {
            try { gm = d->getGainMode(SOAPY_SDR_RX, 0); } catch (...) {}
        }
        os << ",\"has_gain_mode\":" << (has_gm ? "true" : "false")
           << ",\"gain_mode\":" << (gm ? "true" : "false");

        os << ",\"gain_range\":";
        json_range(os, d->getGainRange(SOAPY_SDR_RX, 0));

        os << ",\"gains\":[";
        auto gnames = d->listGains(SOAPY_SDR_RX, 0);
        for (size_t i = 0; i < gnames.size(); i++) {
            if (i) os << ',';
            auto gr = d->getGainRange(SOAPY_SDR_RX, 0, gnames[i]);
            double gv = gr.minimum();
            try { gv = d->getGain(SOAPY_SDR_RX, 0, gnames[i]); } catch (...) {}
            os << "{\"name\":";
            json_str(os, gnames[i]);
            os << ",\"min\":"; json_num(os, gr.minimum());
            os << ",\"max\":"; json_num(os, gr.maximum());
            os << ",\"step\":"; json_num(os, gr.step());
            os << ",\"value\":"; json_num(os, gv);
            os << '}';
        }
        os << ']';

        os << ",\"has_dc_offset_mode\":" << (d->hasDCOffsetMode(SOAPY_SDR_RX, 0) ? "true" : "false")
           << ",\"has_iq_balance_mode\":" << (d->hasIQBalanceMode(SOAPY_SDR_RX, 0) ? "true" : "false")
           << ",\"has_freq_correction\":" << (d->hasFrequencyCorrection(SOAPY_SDR_RX, 0) ? "true" : "false");

        double full_scale = 0.0;
        std::string native_fmt = d->getNativeStreamFormat(SOAPY_SDR_RX, 0, full_scale);
        os << ",\"native_format\":";
        json_str(os, native_fmt);
        os << ",\"native_full_scale\":";
        json_num(os, full_scale);

        os << ",\"stream_formats\":[";
        auto fmts = d->getStreamFormats(SOAPY_SDR_RX, 0);
        for (size_t i = 0; i < fmts.size(); i++) {
            if (i) os << ',';
            json_str(os, fmts[i]);
        }
        os << ']';

        os << ",\"settings\":[";
        auto sinfo = d->getSettingInfo();
        for (size_t i = 0; i < sinfo.size(); i++) {
            if (i) os << ',';
            std::string cur = sinfo[i].value;
            try {
                std::string read_val = d->readSetting(sinfo[i].key);
                if (!read_val.empty()) cur = read_val;
            } catch (...) {}
            json_arginfo(os, sinfo[i], cur);
        }
        os << ']';

        os << ",\"stream_args\":[";
        auto ainfo = d->getStreamArgsInfo(SOAPY_SDR_RX, 0);
        for (size_t i = 0; i < ainfo.size(); i++) {
            if (i) os << ',';
            json_arginfo(os, ainfo[i], ainfo[i].value);
        }
        os << "]}";
        return dup_string(os.str());
    } catch (const std::exception &e) {
        set_err(err, err_len, e.what());
        return nullptr;
    }
}

EXPORT int pxs1ud_soapy_set_frequency(pxs1ud_soapy *h, double hz, char *err, size_t err_len)
{
    if (!h || !h->dev) { set_err(err, err_len, "device is closed"); return -1; }
    try {
        h->dev->setFrequency(SOAPY_SDR_RX, 0, "RF", hz);
        return 0;
    } catch (const std::exception &e) {
        set_err(err, err_len, e.what());
        return -1;
    }
}

EXPORT double pxs1ud_soapy_get_frequency(pxs1ud_soapy *h)
{
    if (!h || !h->dev) return 0.0;
    try { return h->dev->getFrequency(SOAPY_SDR_RX, 0); } catch (...) { return 0.0; }
}

EXPORT int pxs1ud_soapy_set_freq_correction(pxs1ud_soapy *h, double ppm, char *err, size_t err_len)
{
    if (!h || !h->dev) { set_err(err, err_len, "device is closed"); return -1; }
    try {
        h->dev->setFrequencyCorrection(SOAPY_SDR_RX, 0, ppm);
        return 0;
    } catch (const std::exception &e) {
        set_err(err, err_len, e.what());
        return -1;
    }
}

EXPORT int pxs1ud_soapy_set_sample_rate(pxs1ud_soapy *h, double rate, char *err, size_t err_len)
{
    if (!h || !h->dev) { set_err(err, err_len, "device is closed"); return -1; }
    try {
        h->dev->setSampleRate(SOAPY_SDR_RX, 0, rate);
        return 0;
    } catch (const std::exception &e) {
        set_err(err, err_len, e.what());
        return -1;
    }
}

EXPORT double pxs1ud_soapy_get_sample_rate(pxs1ud_soapy *h)
{
    if (!h || !h->dev) return 0.0;
    try { return h->dev->getSampleRate(SOAPY_SDR_RX, 0); } catch (...) { return 0.0; }
}

EXPORT int pxs1ud_soapy_set_bandwidth(pxs1ud_soapy *h, double bw, char *err, size_t err_len)
{
    if (!h || !h->dev) { set_err(err, err_len, "device is closed"); return -1; }
    try {
        h->dev->setBandwidth(SOAPY_SDR_RX, 0, bw);
        return 0;
    } catch (const std::exception &e) {
        set_err(err, err_len, e.what());
        return -1;
    }
}

EXPORT double pxs1ud_soapy_get_bandwidth(pxs1ud_soapy *h)
{
    if (!h || !h->dev) return 0.0;
    try { return h->dev->getBandwidth(SOAPY_SDR_RX, 0); } catch (...) { return 0.0; }
}

EXPORT int pxs1ud_soapy_set_gain_mode(pxs1ud_soapy *h, int automatic, char *err, size_t err_len)
{
    if (!h || !h->dev) { set_err(err, err_len, "device is closed"); return -1; }
    try {
        h->dev->setGainMode(SOAPY_SDR_RX, 0, automatic != 0);
        return 0;
    } catch (const std::exception &e) {
        set_err(err, err_len, e.what());
        return -1;
    }
}

EXPORT int pxs1ud_soapy_set_gain(pxs1ud_soapy *h, const char *name, double value, char *err, size_t err_len)
{
    if (!h || !h->dev) { set_err(err, err_len, "device is closed"); return -1; }
    try {
        if (name && *name) {
            h->dev->setGain(SOAPY_SDR_RX, 0, name, value);
        } else {
            h->dev->setGain(SOAPY_SDR_RX, 0, value);
        }
        return 0;
    } catch (const std::exception &e) {
        set_err(err, err_len, e.what());
        return -1;
    }
}

EXPORT int pxs1ud_soapy_set_dc_offset_mode(pxs1ud_soapy *h, int automatic, char *err, size_t err_len)
{
    if (!h || !h->dev) { set_err(err, err_len, "device is closed"); return -1; }
    try {
        h->dev->setDCOffsetMode(SOAPY_SDR_RX, 0, automatic != 0);
        return 0;
    } catch (const std::exception &e) {
        set_err(err, err_len, e.what());
        return -1;
    }
}

EXPORT int pxs1ud_soapy_set_iq_balance_mode(pxs1ud_soapy *h, int automatic, char *err, size_t err_len)
{
    if (!h || !h->dev) { set_err(err, err_len, "device is closed"); return -1; }
    try {
        h->dev->setIQBalanceMode(SOAPY_SDR_RX, 0, automatic != 0);
        return 0;
    } catch (const std::exception &e) {
        set_err(err, err_len, e.what());
        return -1;
    }
}

EXPORT int pxs1ud_soapy_write_setting(pxs1ud_soapy *h, const char *key, const char *value, char *err, size_t err_len)
{
    if (!h || !h->dev) { set_err(err, err_len, "device is closed"); return -1; }
    if (!key || !*key || !value) { set_err(err, err_len, "invalid setting key or value"); return -1; }
    try {
        h->dev->writeSetting(key, value);
        return 0;
    } catch (const std::exception &e) {
        set_err(err, err_len, e.what());
        return -1;
    }
}

EXPORT int pxs1ud_soapy_start_stream(pxs1ud_soapy *h, const char *stream_args_str, char *err, size_t err_len)
{
    if (!h || !h->dev) { set_err(err, err_len, "device is closed"); return -1; }
    if (h->stream) { set_err(err, err_len, "stream already active"); return -1; }
    try {
        auto fmts = h->dev->getStreamFormats(SOAPY_SDR_RX, 0);
        auto has = [&](const char *f) {
            return std::find(fmts.begin(), fmts.end(), f) != fmts.end();
        };
        std::string chosen = SOAPY_SDR_CF32;
        StreamFormat sf = StreamFormat::CF32;
        if (has(SOAPY_SDR_CF32) || fmts.empty()) {
            chosen = SOAPY_SDR_CF32;
            sf = StreamFormat::CF32;
        } else if (has(SOAPY_SDR_CS16)) {
            chosen = SOAPY_SDR_CS16;
            sf = StreamFormat::CS16;
        } else if (has(SOAPY_SDR_CS8)) {
            chosen = SOAPY_SDR_CS8;
            sf = StreamFormat::CS8;
        } else {
            set_err(err, err_len, "device does not support CF32, CS16, or CS8 stream formats");
            return -1;
        }
        auto sargs = SoapySDR::KwargsFromString(stream_args_str ? stream_args_str : "");
        h->stream = h->dev->setupStream(SOAPY_SDR_RX, chosen, {0}, sargs);
        if (!h->stream) {
            set_err(err, err_len, "SoapySDR setupStream returned null");
            return -1;
        }
        h->format = sf;
        size_t mtu = h->dev->getStreamMTU(h->stream);
        h->mtu = mtu > 0 ? mtu : 16384;
        int ret = h->dev->activateStream(h->stream, 0, 0, 0);
        if (ret != 0) {
            h->dev->closeStream(h->stream);
            h->stream = nullptr;
            std::string msg = std::string("activateStream failed: ") + SoapySDR::errToStr(ret);
            set_err(err, err_len, msg.c_str());
            return -1;
        }
        return 0;
    } catch (const std::exception &e) {
        if (h->stream) {
            try { h->dev->closeStream(h->stream); } catch (...) {}
            h->stream = nullptr;
        }
        set_err(err, err_len, e.what());
        return -1;
    }
}

EXPORT size_t pxs1ud_soapy_mtu(pxs1ud_soapy *h)
{
    return h ? h->mtu : 0;
}

EXPORT int pxs1ud_soapy_read_cf32(pxs1ud_soapy *h, float *out_iq, size_t max_elems, long timeout_us,
                                 int *flags_out, char *err, size_t err_len)
{
    if (!h || !h->dev || !h->stream || !out_iq || !max_elems) {
        set_err(err, err_len, "invalid readStream state");
        return -1;
    }
    try {
        int flags = 0;
        long long time_ns = 0;
        int ret = 0;
        if (h->format == StreamFormat::CF32) {
            void *buffs[1] = {out_iq};
            ret = h->dev->readStream(h->stream, buffs, max_elems, flags, time_ns, timeout_us);
        } else if (h->format == StreamFormat::CS16) {
            h->scratch.resize(max_elems * 4);
            void *buffs[1] = {h->scratch.data()};
            ret = h->dev->readStream(h->stream, buffs, max_elems, flags, time_ns, timeout_us);
            if (ret > 0) {
                const auto *src = reinterpret_cast<const int16_t *>(h->scratch.data());
                constexpr float scale = 1.0f / 32768.0f;
                for (int i = 0; i < ret * 2; i++) out_iq[i] = src[i] * scale;
            }
        } else {
            h->scratch.resize(max_elems * 2);
            void *buffs[1] = {h->scratch.data()};
            ret = h->dev->readStream(h->stream, buffs, max_elems, flags, time_ns, timeout_us);
            if (ret > 0) {
                const auto *src = reinterpret_cast<const int8_t *>(h->scratch.data());
                constexpr float scale = 1.0f / 128.0f;
                for (int i = 0; i < ret * 2; i++) out_iq[i] = src[i] * scale;
            }
        }
        if (flags_out) *flags_out = flags;
        if (ret == SOAPY_SDR_TIMEOUT) return 0;
        if (ret == SOAPY_SDR_OVERFLOW) return -2;
        if (ret < 0) {
            std::string msg = std::string("readStream failed: ") + SoapySDR::errToStr(ret);
            set_err(err, err_len, msg.c_str());
            return -1;
        }
        return ret;
    } catch (const std::exception &e) {
        set_err(err, err_len, e.what());
        return -1;
    }
}
