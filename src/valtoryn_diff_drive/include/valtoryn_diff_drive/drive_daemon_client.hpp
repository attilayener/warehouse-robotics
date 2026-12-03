#ifndef VALTORYN_DIFF_DRIVE__DRIVE_DAEMON_CLIENT_HPP_
#define VALTORYN_DIFF_DRIVE__DRIVE_DAEMON_CLIENT_HPP_

// TCP client for the Valtoryn drive daemon (ADR-014).
//
// The daemon owns the CAN bus and serves joint I/O as JSON-lines over
// TCP. This client is the physical-backend transport for
// DiffDriveHardware: it sends velocity commands and reads back joint
// position/velocity/state, mapping them onto the ros2_control interfaces.
//
// Linux/POSIX sockets only; fails closed on any transport or protocol
// error so an unreachable or misbehaving daemon can never produce
// fabricated motion.

#include <string>
#include <vector>

namespace valtoryn_diff_drive
{

struct JointFeedback
{
  double position{0.0};    // rad
  double velocity{0.0};    // rad/s
  std::string state;       // CiA 402 state string, e.g. "operation_enabled"
  bool fault{false};
};

class DriveDaemonClient
{
public:
  DriveDaemonClient() = default;
  ~DriveDaemonClient();

  DriveDaemonClient(const DriveDaemonClient &) = delete;
  DriveDaemonClient & operator=(const DriveDaemonClient &) = delete;

  /// Connect to "tcp://host:port" (or bare "host:port"). Throws on failure.
  void connect(const std::string & url, int timeout_ms = 2000);

  /// Close the socket if open.
  void disconnect() noexcept;

  bool is_connected() const { return fd_ >= 0; }

  /// Send the CiA 402 enable sequence; returns true on success.
  bool enable();

  /// Send the disable/quick-stop sequence; returns true on success.
  bool disable();

  /// Send target velocities (rad/s, same order as joint_names) and parse
  /// the returned state snapshot. Returns false on transport/protocol error.
  bool command(const std::vector<std::string> & joint_names,
               const std::vector<double> & velocities_rad_s,
               std::vector<JointFeedback> & feedback);

  /// Fetch a state snapshot without commanding motion.
  bool read_state(const std::vector<std::string> & joint_names,
                  std::vector<JointFeedback> & feedback);

private:
  /// Send one JSON line and read the single-line reply. Throws on error.
  std::string exchange(const std::string & request_json);

  bool parse_feedback(const std::string & reply_json,
                      const std::vector<std::string> & joint_names,
                      std::vector<JointFeedback> & feedback) const;

  int fd_{-1};
  int timeout_ms_{2000};
};

}  // namespace valtoryn_diff_drive

#endif  // VALTORYN_DIFF_DRIVE__DRIVE_DAEMON_CLIENT_HPP_
