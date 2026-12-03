#ifndef VALTORYN_DIFF_DRIVE__JSON_MINIMAL_HPP_
#define VALTORYN_DIFF_DRIVE__JSON_MINIMAL_HPP_

// Minimal JSON parser for the drive-daemon protocol.
//
// Scope: objects, arrays, strings (with escapes), numbers, true/false/null.
// Sufficient for the daemon's flat state/command documents; not a general
// JSON library. Throws std::runtime_error on malformed input.

#include <cctype>
#include <map>
#include <memory>
#include <stdexcept>
#include <string>
#include <variant>
#include <vector>

namespace valtoryn_diff_drive
{
namespace json
{

struct Value;
using Object = std::map<std::string, Value>;
using Array = std::vector<Value>;

struct Value
{
  using Storage = std::variant<std::nullptr_t, bool, double, std::string, Array, Object>;
  Storage data;

  Value() : data(nullptr) {}
  Value(std::nullptr_t) : data(nullptr) {}
  Value(bool b) : data(b) {}
  Value(double d) : data(d) {}
  Value(int i) : data(static_cast<double>(i)) {}
  Value(const char * s) : data(std::string(s)) {}
  Value(std::string s) : data(std::move(s)) {}
  Value(Array a) : data(std::move(a)) {}
  Value(Object o) : data(std::move(o)) {}

  bool is_null() const { return std::holds_alternative<std::nullptr_t>(data); }
  bool is_bool() const { return std::holds_alternative<bool>(data); }
  bool is_number() const { return std::holds_alternative<double>(data); }
  bool is_string() const { return std::holds_alternative<std::string>(data); }
  bool is_array() const { return std::holds_alternative<Array>(data); }
  bool is_object() const { return std::holds_alternative<Object>(data); }

  bool as_bool(bool fallback = false) const
  {
    return is_bool() ? std::get<bool>(data) : fallback;
  }
  double as_number(double fallback = 0.0) const
  {
    if (is_number()) return std::get<double>(data);
    if (is_bool()) return std::get<bool>(data) ? 1.0 : 0.0;
    return fallback;
  }
  const std::string & as_string() const
  {
    static const std::string empty;
    return is_string() ? std::get<std::string>(data) : empty;
  }
  const Object & as_object() const
  {
    static const Object empty;
    return is_object() ? std::get<Object>(data) : empty;
  }
  const Array & as_array() const
  {
    static const Array empty;
    return is_array() ? std::get<Array>(data) : empty;
  }

  const Value * find(const std::string & key) const
  {
    if (!is_object()) return nullptr;
    auto it = std::get<Object>(data).find(key);
    return it == std::get<Object>(data).end() ? nullptr : &it->second;
  }
};

class Parser
{
public:
  explicit Parser(const std::string & text) : s_(text) {}

  Value parse()
  {
    Value v = parse_value();
    ws();
    if (pos_ != s_.size()) throw std::runtime_error("trailing characters in JSON");
    return v;
  }

private:
  const std::string & s_;
  size_t pos_ = 0;

  void ws()
  {
    while (pos_ < s_.size() && std::isspace(static_cast<unsigned char>(s_[pos_]))) ++pos_;
  }
  char peek() const { return pos_ < s_.size() ? s_[pos_] : '\0'; }
  char get()
  {
    if (pos_ >= s_.size()) throw std::runtime_error("unexpected end of JSON");
    return s_[pos_++];
  }
  void expect(char c)
  {
    if (get() != c) throw std::runtime_error("unexpected character in JSON");
  }

  Value parse_value()
  {
    ws();
    switch (peek())
    {
      case '{': return parse_object();
      case '[': return parse_array();
      case '"': return Value(parse_string());
      case 't': literal("true"); return Value(true);
      case 'f': literal("false"); return Value(false);
      case 'n': literal("null"); return Value(nullptr);
      default: return Value(parse_number());
    }
  }

  void literal(const char * word)
  {
    for (const char * p = word; *p; ++p) expect(*p);
  }

  std::string parse_string()
  {
    expect('"');
    std::string out;
    while (true)
    {
      char c = get();
      if (c == '"') break;
      if (c == '\\')
      {
        char e = get();
        switch (e)
        {
          case '"': out += '"'; break;
          case '\\': out += '\\'; break;
          case '/': out += '/'; break;
          case 'b': out += '\b'; break;
          case 'f': out += '\f'; break;
          case 'n': out += '\n'; break;
          case 'r': out += '\r'; break;
          case 't': out += '\t'; break;
          case 'u':
          {
            // minimal \uXXXX -> UTF-8 (BMP only; surrogate pairs unsupported)
            unsigned cp = 0;
            for (int i = 0; i < 4; ++i)
            {
              char h = get();
              cp <<= 4;
              if (h >= '0' && h <= '9') cp += h - '0';
              else if (h >= 'a' && h <= 'f') cp += h - 'a' + 10;
              else if (h >= 'A' && h <= 'F') cp += h - 'A' + 10;
              else throw std::runtime_error("bad unicode escape");
            }
            if (cp < 0x80) out += static_cast<char>(cp);
            else if (cp < 0x800)
            {
              out += static_cast<char>(0xC0 | (cp >> 6));
              out += static_cast<char>(0x80 | (cp & 0x3F));
            }
            else
            {
              out += static_cast<char>(0xE0 | (cp >> 12));
              out += static_cast<char>(0x80 | ((cp >> 6) & 0x3F));
              out += static_cast<char>(0x80 | (cp & 0x3F));
            }
            break;
          }
          default: throw std::runtime_error("bad escape in JSON string");
        }
      }
      else
      {
        out += c;
      }
    }
    return out;
  }

  double parse_number()
  {
    size_t start = pos_;
    if (peek() == '-') ++pos_;
    while (std::isdigit(static_cast<unsigned char>(peek()))) ++pos_;
    if (peek() == '.')
    {
      ++pos_;
      while (std::isdigit(static_cast<unsigned char>(peek()))) ++pos_;
    }
    if (peek() == 'e' || peek() == 'E')
    {
      ++pos_;
      if (peek() == '+' || peek() == '-') ++pos_;
      while (std::isdigit(static_cast<unsigned char>(peek()))) ++pos_;
    }
    if (pos_ == start) throw std::runtime_error("expected JSON value");
    return std::stod(s_.substr(start, pos_ - start));
  }

  Value parse_array()
  {
    expect('[');
    Array arr;
    ws();
    if (peek() == ']') { ++pos_; return Value(std::move(arr)); }
    while (true)
    {
      arr.push_back(parse_value());
      ws();
      char c = get();
      if (c == ']') break;
      if (c != ',') throw std::runtime_error("expected ',' or ']' in array");
    }
    return Value(std::move(arr));
  }

  Value parse_object()
  {
    expect('{');
    Object obj;
    ws();
    if (peek() == '}') { ++pos_; return Value(std::move(obj)); }
    while (true)
    {
      ws();
      std::string key = parse_string();
      ws();
      expect(':');
      obj.emplace(std::move(key), parse_value());
      ws();
      char c = get();
      if (c == '}') break;
      if (c != ',') throw std::runtime_error("expected ',' or '}' in object");
    }
    return Value(std::move(obj));
  }
};

inline Value parse(const std::string & text)
{
  return Parser(text).parse();
}

}  // namespace json
}  // namespace valtoryn_diff_drive

#endif  // VALTORYN_DIFF_DRIVE__JSON_MINIMAL_HPP_
