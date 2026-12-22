#pragma once

// Small JSON string helpers shared by the live.json and profile writers. Strings are
// escaped per JSON (control bytes as \u00XX); numbers are formatted with a fixed
// number of decimals and non-finite values become null.

#include <cmath>
#include <cstdio>
#include <string>

namespace mwobs
{

inline void JsonAppendQuoted(std::string& aOut, const std::string& aValue)
{
    aOut += '"';
    for (unsigned char c : aValue)
    {
        switch (c)
        {
        case '"':
            aOut += "\\\"";
            break;
        case '\\':
            aOut += "\\\\";
            break;
        case '\b':
            aOut += "\\b";
            break;
        case '\f':
            aOut += "\\f";
            break;
        case '\n':
            aOut += "\\n";
            break;
        case '\r':
            aOut += "\\r";
            break;
        case '\t':
            aOut += "\\t";
            break;
        default:
            if (c < 0x20)
            {
                char buf[8];
                std::snprintf(buf, sizeof(buf), "\\u%04x", static_cast<unsigned>(c));
                aOut += buf;
            }
            else
            {
                aOut += static_cast<char>(c);
            }
            break;
        }
    }
    aOut += '"';
}

inline void JsonAppendDouble(std::string& aOut, double aValue, int aDecimals = 3)
{
    if (!std::isfinite(aValue))
    {
        aOut += "null";
        return;
    }
    char buf[48];
    std::snprintf(buf, sizeof(buf), "%.*f", aDecimals, aValue);
    aOut += buf;
}

inline void JsonAppendKey(std::string& aOut, const char* aKey)
{
    JsonAppendQuoted(aOut, aKey);
    aOut += ':';
}

inline void JsonAppendStringField(std::string& aOut, const char* aKey, const std::string& aValue, bool aComma = true)
{
    JsonAppendQuoted(aOut, aKey);
    aOut += ':';
    JsonAppendQuoted(aOut, aValue);
    if (aComma)
        aOut += ',';
}

inline void JsonAppendIntField(std::string& aOut, const char* aKey, long long aValue, bool aComma = true)
{
    JsonAppendQuoted(aOut, aKey);
    aOut += ':';
    char buf[32];
    std::snprintf(buf, sizeof(buf), "%lld", aValue);
    aOut += buf;
    if (aComma)
        aOut += ',';
}

inline void JsonAppendDoubleField(std::string& aOut, const char* aKey, double aValue, int aDecimals = 3,
                                  bool aComma = true)
{
    JsonAppendQuoted(aOut, aKey);
    aOut += ':';
    JsonAppendDouble(aOut, aValue, aDecimals);
    if (aComma)
        aOut += ',';
}

inline void JsonAppendBoolField(std::string& aOut, const char* aKey, bool aValue, bool aComma = true)
{
    JsonAppendQuoted(aOut, aKey);
    aOut += ':';
    aOut += aValue ? "true" : "false";
    if (aComma)
        aOut += ',';
}

} // namespace mwobs
