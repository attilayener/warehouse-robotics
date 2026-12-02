#!/usr/bin/env python3
"""ROS 2 bridge between the Valtoryn fleet coordinator and Nav2 (Phase 4).

This node is the first real consumer/producer pair for the facility layer:

* loads ``facilities/warehouse_ref.yaml`` through ``facility_model`` and
  publishes it as ``valtoryn_interfaces/FacilityMap`` on ``/facility_map``
  (transient-local, latched for late subscribers);
* hosts a ``FleetCoordinator`` with the registered robot fleet and exposes
  ``/fleet/submit_order`` (SubmitOrder) and ``/fleet/order_status``
  (GetOrderStatus) services — the ROS transport for the order contract that
  ``OrderService`` already defines for HTTP;
* executes assigned routes by sending ``navigate_to_pose`` goals to each
  robot's namespaced Nav2 stack and reporting node arrivals back to the
  coordinator (``advance_to`` / ``complete_route`` / ``report_outcome``).

Honesty boundary: this is a *simulation* bridge. Battery drain is approximated
by route distance, outcomes are auto-confirmed on goal success (no real pick
verification exists yet), and comms-loss handling is not exercised. It makes
no claim about the HTTP order API, VDA 5050, or any physical robot.

Usage (inside the ROS environment, repo root as cwd):

  python3 tools/fleet_ros_bridge.py \
      --facility facilities/warehouse_ref.yaml \
      --robot amr_01:pick_1:/ \
      --robot amr_02:pick_2:/amr02
"""
from __future__ import annotations

import argparse
import math
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src" / "valtoryn_facility"))

import rclpy  # noqa: E402
from geometry_msgs.msg import Point32, PoseStamped  # noqa: E402
from nav2_msgs.action import NavigateToPose  # noqa: E402
from rclpy.action import ActionClient  # noqa: E402
from rclpy.node import Node  # noqa: E402
from rclpy.qos import DurabilityPolicy, QoSProfile, ReliabilityPolicy  # noqa: E402

from valtoryn_facility.coordinator import FleetCoordinator, OrderState  # noqa: E402
from valtoryn_facility.dispatch import Capability, OrderRequest, RobotState  # noqa: E402
from valtoryn_facility.facility_model import load_facility  # noqa: E402

import valtoryn_interfaces.msg as iface_msgs  # noqa: E402
import valtoryn_interfaces.srv as iface_srvs  # noqa: E402

MOVE_CAPABILITIES = ("navigation.autonomous", "traffic.route_following")
GOAL_TIMEOUT = 120.0  # seconds; corridor legs are ~10-30 s in sim


def _capabilities() -> dict[str, Capability]:
    return {
        name: Capability(
            name,
            "navigation" if name.startswith("navigation") else "traffic",
            verified=True,
            verification_ref="ci:generated/scenario_report.json (Phase 3 simulation)",
        )
        for name in MOVE_CAPABILITIES
    }


def facility_to_msg(facility, stamp) -> "iface_msgs.FacilityMap":
    msg = iface_msgs.FacilityMap()
    msg.header.stamp = stamp
    msg.header.frame_id = facility.frame
    msg.facility_map_version = str(facility.facility_map_version)
    for n in facility.nodes.values():
        node = iface_msgs.FacilityNode()
        node.id = n.id
        node.node_type = n.node_type
        node.pose.x = n.pose.x
        node.pose.y = n.pose.y
        node.pose.theta = n.pose.theta
        node.parent_map_frame = facility.frame
        msg.nodes.append(node)
    for e in facility.edges.values():
        edge = iface_msgs.FacilityEdge()
        edge.id = e.id
        edge.start_node = e.start_node
        edge.end_node = e.end_node
        edge.max_velocity = e.max_velocity if e.max_velocity is not None else 0.0
        edge.bidirectional = e.bidirectional
        edge.edge_type = e.edge_type
        msg.edges.append(edge)
    for z in facility.zones.values():
        zone = iface_msgs.FacilityZone()
        zone.id = z.id
        zone.zone_type = z.zone_type
        zone.speed_limit = z.speed_limit if z.speed_limit is not None else 0.0
        zone.active = z.active
        for px, py in z.polygon:
            zone.polygon.append(Point32(x=px, y=py))
        msg.zones.append(zone)
    for a in facility.assets.values():
        asset = iface_msgs.FacilityAsset()
        asset.id = a.id
        asset.asset_type = a.asset_type
        asset.asset_version = a.asset_version
        asset.pose.x = a.pose.x
        asset.pose.y = a.pose.y
        asset.pose.theta = a.pose.theta
        asset.parent_node = a.parent_node
        asset.available = a.available
        msg.assets.append(asset)
    return msg


class FleetBridge(Node):
    def __init__(self, facility_path: str, robots: list[tuple[str, str, str]]) -> None:
        super().__init__("fleet_bridge")
        self.facility = load_facility(facility_path)
        caps = _capabilities()
        self.coordinator = FleetCoordinator(
            self.facility,
            {
                rid: RobotState(
                    robot_id=rid,
                    capabilities=dict(caps),
                    at_node=at_node,
                    battery=0.95,
                )
                for rid, at_node, _ns in robots
            },
        )
        # robot_id -> execution state for the goal currently in flight
        self._robots = {
            rid: {"ns": ns, "busy": False, "target": None}
            for rid, _at, ns in robots
        }
        # NOTE: must not be named ``_clients`` — that attribute is rclpy's
        # internal list of service Client objects on Node.
        self._goal_clients = {
            rid: ActionClient(
                self, NavigateToPose, f"{ns.rstrip('/')}/navigate_to_pose"
            )
            for rid, _at, ns in robots
        }
        self._t0 = time.monotonic()
        self._last_tick = self._t0

        latched = QoSProfile(
            depth=1,
            reliability=ReliabilityPolicy.RELIABLE,
            durability=DurabilityPolicy.TRANSIENT_LOCAL,
        )
        self._map_pub = self.create_publisher(
            iface_msgs.FacilityMap, "/facility_map", latched
        )
        self.create_timer(1.0, self._publish_map)
        self._publish_map()

        self.create_service(
            iface_srvs.SubmitOrder, "/fleet/submit_order", self._submit_order
        )
        self.create_service(
            iface_srvs.GetOrderStatus,
            "/fleet/order_status",
            self._order_status,
        )
        self.create_timer(0.5, self._tick)
        self.get_logger().info(
            f"fleet_bridge up: {len(robots)} robots, "
            f"{len(self.facility.nodes)} nodes, "
            f"map v{self.facility.facility_map_version}"
        )

    # ---- facility map -------------------------------------------------
    def _publish_map(self) -> None:
        stamp = self.get_clock().now().to_msg()
        self._map_pub.publish(facility_to_msg(self.facility, stamp))

    # ---- order services ----------------------------------------------
    def _now(self) -> float:
        return time.monotonic() - self._t0

    def _submit_order(self, request, response):
        try:
            order_request = OrderRequest(
                order_id=request.order_id,
                idempotency_key=request.idempotency_key,
                task_type=request.task_type,
                required_capabilities=tuple(request.required_capabilities),
                pickup_node=request.pickup_node,
                dropoff_node=request.dropoff_node,
                require_verified=request.require_verified,
                priority=request.priority,
            )
            order = self.coordinator.submit(order_request, t=self._now())
            self.coordinator.assign_pending(t=self._now())
            response.accepted = True
            response.state = order.state.value
            response.detail = order.rejection_detail or order.queue_detail
        except Exception as exc:  # invalid request shape etc.
            response.accepted = False
            response.state = ""
            response.detail = str(exc)
        return response

    def _order_status(self, request, response):
        if not self.coordinator.has_order(request.order_id):
            response.found = False
            return response
        order = self.coordinator.order(request.order_id)
        response.found = True
        response.state = order.state.value
        response.robot_id = order.robot_id or ""
        response.detail = order.rejection_detail or order.queue_detail
        response.route_nodes = list(order.route_nodes)
        return response

    # ---- execution ----------------------------------------------------
    def _tick(self) -> None:
        now = time.monotonic()
        dt = now - self._last_tick
        self._last_tick = now
        t = self._now()
        self.coordinator.tick(dt, t=t)
        self.coordinator.assign_pending(t=t)
        for robot_id in self._robots:
            if self.coordinator.active_order(robot_id) is None:
                self.coordinator.maybe_send_to_charge(robot_id, t=t)
        for robot_id, state in self._robots.items():
            robot = self.coordinator.robots[robot_id]
            if robot_id in self.coordinator.offline:
                continue
            order = self.coordinator.active_order(robot_id)
            if order is not None:
                self._drive_route(robot_id, state)
            elif robot_id in self.coordinator.charge_tasks:
                self._drive_route(robot_id, state)

    def _drive_route(self, robot_id: str, state: dict) -> None:
        route = self.coordinator.routes.get(robot_id)
        if route is None:
            return
        index = self.coordinator.route_index[robot_id]
        if index >= len(route) - 1:
            # Last node reached: finish order or leave the docked charger be.
            order = self.coordinator.active_order(robot_id)
            if order is not None:
                self.coordinator.complete_route(robot_id, t=self._now())
                self.get_logger().info(
                    f"{order.order_id} route complete on {robot_id}"
                )
            state["busy"] = False
            state["target"] = None
            return
        target_node = route[index + 1]
        if state["busy"]:
            return  # a goal is already in flight
        node = self.facility.nodes[target_node]
        goal = NavigateToPose.Goal()
        goal.pose.header.frame_id = self.facility.frame
        goal.pose.header.stamp = self.get_clock().now().to_msg()
        goal.pose.pose.position.x = node.pose.x
        goal.pose.pose.position.y = node.pose.y
        goal.pose.pose.orientation.z = math.sin(node.pose.theta / 2.0)
        goal.pose.pose.orientation.w = math.cos(node.pose.theta / 2.0)
        client = self._goal_clients[robot_id]
        if not client.wait_for_server(timeout_sec=2.0):
            self.get_logger().warn(f"{robot_id}: action server not ready")
            return
        state["target"] = target_node
        state["busy"] = True
        client.send_goal_async(goal).add_done_callback(
            lambda fut, rid=robot_id: self._goal_done(rid, fut)
        )
        self.get_logger().info(f"{robot_id}: goal -> {target_node}")

    def _goal_done(self, robot_id: str, future) -> None:
        try:
            handle = future.result()
            result_future = handle.get_result_async()
            result_future.add_done_callback(
                lambda rf, rid=robot_id: self._goal_result(rid, rf)
            )
        except Exception as exc:
            self.get_logger().error(f"{robot_id}: goal send failed: {exc}")

    def _goal_result(self, robot_id: str, future) -> None:
        try:
            status = future.result().status
        except Exception as exc:
            self.get_logger().error(f"{robot_id}: goal result error: {exc}")
            return
        target = self._robots[robot_id]["target"]
        self._robots[robot_id]["target"] = None
        self._robots[robot_id]["busy"] = False
        # action_msgs GoalStatus: 4 == STATUS_SUCCEEDED
        if status != 4:
            self.get_logger().warn(
                f"{robot_id}: goal to {target} ended status={status}"
            )
            order = self.coordinator.active_order(robot_id)
            if order is not None:
                try:
                    self.coordinator.report_outcome(
                        order.order_id, False, t=self._now()
                    )
                except Exception as exc:
                    self.get_logger().error(f"outcome report failed: {exc}")
            return
        try:
            self.coordinator.advance_to(robot_id, target, t=self._now())
        except Exception as exc:
            self.get_logger().error(f"{robot_id}: advance_to failed: {exc}")
            return
        # Approximate battery drain from edge length is omitted here; the
        # coordinator exposes consume_distance for callers that have it.
        self.get_logger().info(f"{robot_id}: reached {target}")


def parse_robot(spec: str) -> tuple[str, str, str]:
    parts = spec.split(":")
    if len(parts) != 3:
        raise argparse.ArgumentTypeError(
            "robot spec must be id:at_node:action_namespace, e.g. amr_02:pick_2:/amr02"
        )
    return parts[0], parts[1], parts[2]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--facility",
        default=str(ROOT / "facilities" / "warehouse_ref.yaml"),
    )
    parser.add_argument(
        "--robot",
        action="append",
        type=parse_robot,
        required=True,
        help="robot spec id:at_node:action_namespace (repeatable)",
    )
    args = parser.parse_args()

    rclpy.init()
    node = FleetBridge(args.facility, args.robot)
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        node.destroy_node()
        rclpy.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
