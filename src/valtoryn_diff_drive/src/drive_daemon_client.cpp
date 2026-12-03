#include "valtoryn_diff_drive/drive_daemon_client.hpp"

#include <arpa/inet.h>
#include <cerrno>
#include <cmath>
#include <cstdio>
#include <cstring>
#include <netdb.h>
#include <stdexcept>
#include <sys/socket.h>
#include <sys/time.h>
#include <unistd.h>

#include "valtoryn_diff_drive/json_minimal.hpp"

namespace valtoryn_diff_drive
{

namespace
{

std::pair<std::string, int> parse_url(const std::string & url)
{
  std::string u = url;
  const std::string prefix = "tcp://";
  if (u.rfind(prefix, 0) == 0) u = u.substr(prefix.size());
  auto colon = u.rfind(':');
  if (colon == std::string::npos)
  {
    return {u, 7700};
  }
  return {u.substr(0, colon), std::stoi(u.substr(colon + 1))};
}

void set_timeout(int fd, int timeout_ms)
{
  timeval tv{};
  tv.tv_sec = timeout_ms / 1000;
  tv.tv_usec = (timeout_ms % 1000) * 1000;
  setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
  setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));
}

}  // namespace

DriveDaemonClient::~DriveDaemonClient()
{
  disconnect();
}

void DriveDaemonClient::connect(const std::string & url, int timeout_ms)
{
  disconnect();
  timeout_ms_ = timeout_ms;
  auto [host, port] = parse_url(url);

  addrinfo hints{};
  hints.ai_family = AF_UNSPEC;
  hints.ai_socktype = SOCK_STREAM;
  addrinfo * res = nullptr;
  std::string port_str = std::to_string(port);
  int gai = getaddrinfo(host.c_str(), port_str.c_str(), &hints, &res);
  if (gai != 0)
  {
    throw std::runtime_error("drive daemon DNS/connect failed: " + std::string(gai_strerror(gai)));
  }

  int fd = -1;
  for (addrinfo * ai = res; ai != nullptr; ai = ai->ai_next)
  {
    fd = ::socket(ai->ai_family, ai->ai_socktype, ai->ai_protocol);
    if (fd < 0) continue;
    if (::connect(fd, ai->ai_addr, ai->ai_addrlen) == 0)
    {
      break;
    }
    ::close(fd);
    fd = -1;
  }
  freeaddrinfo(res);
  if (fd < 0)
  {
    throw std::runtime_error("drive daemon connect failed for " + url);
  }
  set_timeout(fd, timeout_ms);
  fd_ = fd;
}

void DriveDaemonClient::disconnect() noexcept
{
  if (fd_ >= 0)
  {
    ::close(fd_);
    fd_ = -1;
  }
}

std::string DriveDaemonClient::exchange(const std::string & request_json)
{
  if (fd_ < 0) throw std::runtime_error("drive daemon not connected");

  std::string payload = request_json;
  if (payload.empty() || payload.back() != '\n') payload += '\n';

  size_t sent = 0;
  while (sent < payload.size())
  {
    ssize_t n = ::send(fd_, payload.data() + sent, payload.size() - sent, 0);
    if (n <= 0) throw std::runtime_error("drive daemon send failed");
    sent += static_cast<size_t>(n);
  }

  std::string reply;
  char buf[4096];
  while (reply.find('\n') == std::string::npos)
  {
    ssize_t n = ::recv(fd_, buf, sizeof(buf), 0);
    if (n <= 0) throw std::runtime_error("drive daemon recv failed/timeout");
    reply.append(buf, static_cast<size_t>(n));
    if (reply.size() > 1 << 20) throw std::runtime_error("drive daemon reply too large");
  }
  auto nl = reply.find('\n');
  return reply.substr(0, nl);
}

bool DriveDaemonClient::parse_feedback(
  const std::string & reply_json,
  const std::vector<std::string> & joint_names,
  std::vector<JointFeedback> & feedback) const
{
  json::Value root;
  try
  {
    root = json::parse(reply_json);
  }
  catch (const std::exception &)
  {
    return false;
  }
  if (root.find("type") == nullptr || root.find("type")->as_string() != "state")
  {
    return false;
  }
  const json::Value * drives = root.find("drives");
  if (drives == nullptr || !drives->is_object()) return false;

  feedback.assign(joint_names.size(), JointFeedback{});
  for (size_t i = 0; i < joint_names.size(); ++i)
  {
    const json::Value * j = drives->find(joint_names[i]);
    if (j == nullptr) return false;
    feedback[i].position = j->find("position") ? j->find("position")->as_number() : 0.0;
    feedback[i].velocity = j->find("velocity") ? j->find("velocity")->as_number() : 0.0;
    feedback[i].state = j->find("state") ? j->find("state")->as_string() : "";
    feedback[i].fault = j->find("fault") ? j->find("fault")->as_bool() : false;
    if (!std::isfinite(feedback[i].position) || !std::isfinite(feedback[i].velocity))
    {
      return false;
    }
  }
  return true;
}

bool DriveDaemonClient::enable()
{
  try
  {
    std::string reply = exchange("{\"type\":\"enable\"}");
    json::Value root = json::parse(reply);
    const json::Value * en = root.find("enabled");
    return en != nullptr && en->as_bool();
  }
  catch (const std::exception &)
  {
    return false;
  }
}

bool DriveDaemonClient::disable()
{
  try
  {
    exchange("{\"type\":\"disable\"}");
    return true;
  }
  catch (const std::exception &)
  {
    return false;
  }
}

bool DriveDaemonClient::command(
  const std::vector<std::string> & joint_names,
  const std::vector<double> & velocities_rad_s,
  std::vector<JointFeedback> & feedback)
{
  if (joint_names.size() != velocities_rad_s.size()) return false;
  // Build the command JSON manually (fixed schema, values are finite doubles).
  std::string req = "{\"type\":\"command\",\"commands\":{";
  bool first = true;
  char num[64];
  for (size_t i = 0; i < joint_names.size(); ++i)
  {
    double v = velocities_rad_s[i];
    if (!std::isfinite(v)) v = 0.0;
    if (!first) req += ',';
    first = false;
    req += '"' + joint_names[i] + "\":";
    std::snprintf(num, sizeof(num), "%.6f", v);
    req += num;
  }
  req += "}}";
  try
  {
    return parse_feedback(exchange(req), joint_names, feedback);
  }
  catch (const std::exception &)
  {
    return false;
  }
}

bool DriveDaemonClient::read_state(
  const std::vector<std::string> & joint_names,
  std::vector<JointFeedback> & feedback)
{
  try
  {
    return parse_feedback(exchange("{\"type\":\"state\"}"), joint_names, feedback);
  }
  catch (const std::exception &)
  {
    return false;
  }
}

}  // namespace valtoryn_diff_drive
