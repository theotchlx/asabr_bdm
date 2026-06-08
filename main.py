#!/usr/bin/env python3

"""A-SABR Bundle Dispatch Module for uD3TN via AAP2.

Loads an A-SABR-format contact plan into an A-SABR router, then acts as a BUNDLE_DISPATCH client for uD3TN : for every dispatch event received from uD3TN, compute the next hop using A-SABR, and reply with the corresponding node EID.

Usage:
    python main.py <contact_plan.cp> <eid_map.json> [options]

The EID/CLA map JSON file must map EID node strings (as returned by pyd3tn.eid.get_node_id) to A-SABR node names present in the contact plan, as well as CLA addresses, for every node that participates in routing. Example:

{
    "dtn://node2.dtn/": {"name": "node2", "cla_addr": "mtcp:127.0.0.1:4225"},
}

The local uD3TN node must be included so that A-SABR knows where it is routing from.
"""

import argparse
import json
import logging
import sys
import threading
import time

from pyd3tn.eid import get_node_id

from ud3tn_utils.aap2 import (
    AAP2UnixClient,
    AAP2TCPClient,
    AAP2ServerDisconnected,
    AAPMessage,
    AAPResponse,
    AuthType,
    DispatchReason,
    DispatchResult,
    Link,
    LinkFlags,
    LinkStatus,
    ResponseStatus,
)
from ud3tn_utils.aap2.bin.helpers import (
    add_common_parser_arguments,
    add_keepalive_parser_argument,
    argparse_non_empty_str,
    get_secret_from_args,
    initialize_logger,
)
from a_sabr_python import AsabrRouter, AsabrBundle


# Only dispatch bundles that have no FIB entry; all other reasons are informational (TX feedback) and we just acknowledge them.
VALID_DISPATCH_REASONS = (
    DispatchReason.DISPATCH_REASON_NO_FIB_ENTRY,
)


def _parse_eid_map(raw: dict) -> tuple[dict[str, str], dict[str, str]]:
    """Parse the EID/CLA map JSON.

    Expected format: {"<eid>": {"name": "<name>", "cla_addr": "<addr>|null"}}.
    Also accepts the compact string form {"<eid>": "<name>"} for nodes without
    a CLA address.  Returns a pair of (eid_to_name, eid_to_cla_addr).
    """
    eid_to_name: dict[str, str] = {}
    eid_to_cla_addr: dict[str, str] = {}
    for eid, value in raw.items():
        if isinstance(value, str):
            eid_to_name[eid] = value
        else:
            eid_to_name[eid] = value["name"]
            cla_addr = value.get("cla_addr")
            if cla_addr:
                eid_to_cla_addr[eid] = cla_addr
    return eid_to_name, eid_to_cla_addr


def _configure_link(fib_client, node_eid: str, cla_addr: str, is_up: bool) -> None:
    status = LinkStatus.LINK_STATUS_UP if is_up else LinkStatus.LINK_STATUS_DOWN
    fib_client.send(AAPMessage(link=Link(
        status=status,
        flag=LinkFlags.LINK_FLAG_DIRECT,
        peer_node_id=node_eid,
        peer_cla_addr=cla_addr,
    )))
    fib_client.receive_response()
    logger.info("Link %s: %s via %s", "UP" if is_up else "DOWN", node_eid, cla_addr)


def _run_link_scheduler(
    local_id: int,
    contacts,
    id_to_eid: dict[int, str],
    id_to_cla_addr: dict[int, str],
    fib_client,
) -> None:
    """Run in a background thread: bring links UP/DOWN at contact start/end times.

    Contacts that are already active at startup are brought up immediately.
    Past end-time contacts are silently skipped.
    """
    events: list[tuple[float, bool, str, str]] = []
    for c in contacts:
        if c.tx_node != local_id:
            continue
        rx_eid = id_to_eid.get(c.rx_node)
        cla_addr = id_to_cla_addr.get(c.rx_node)
        if rx_eid is None or cla_addr is None:
            continue
        events.append((c.start_time, True, rx_eid, cla_addr))
        events.append((c.end_time, False, rx_eid, cla_addr))
    events.sort()

    now = time.time()
    for event_time, is_up, rx_eid, cla_addr in events:
        if event_time <= now:
            if is_up:
                _configure_link(fib_client, rx_eid, cla_addr, True)
        else:
            delay = event_time - time.time()
            if delay > 0:
                time.sleep(delay)
            _configure_link(fib_client, rx_eid, cla_addr, is_up)

logger = logging.getLogger(__name__)


def _eid_node(eid: str) -> str:
    """Return the node-level identifier for an EID.

    Calls pyd3tn's get_node_id when the EID looks like a full service EID,
    falls back to stripping trailing slashes for bare node EIDs.
    """
    try:
        return get_node_id(eid)
    except Exception:
        return eid.rstrip("/")


class AsabrBdmRouter:
    """A-SABR router decorated with a bidirectional EID <-> node-ID map.

    Args:
        cp_file: Path to an A-SABR contact plan file.
        router_type: A-SABR routing algorithm name (e.g. "VolCgrHybridParenting").
        eid_to_name: Dict mapping EID node strings to A-SABR node names.
    """

    def __init__(
        self,
        cp_file: str,
        router_type: str,
        eid_to_name: dict,
        eid_to_cla_addr: dict[str, str] | None = None,
    ) -> None:
        logger.info("Loading contact plan '%s' with router '%s'.",
                    cp_file, router_type)
        self._router = AsabrRouter(cp_file, router_type=router_type)

        all_cp_nodes = self._router.get_all_nodes()
        logger.debug("Nodes in contact plan: %s", list(all_cp_nodes.keys()))

        # Bidirectional maps built from eid_to_name + the CP's node IDs.
        self._eid_to_id: dict[str, int] = {}
        self._id_to_eid: dict[int, str] = {}

        for eid_node, cp_name in eid_to_name.items():
            asabr_id = all_cp_nodes.get(cp_name)
            if asabr_id is None:
                logger.warning(
                    "Node '%s' (EID: '%s') not found in contact plan; skipping.",
                    cp_name, eid_node,
                )
                continue
            self._eid_to_id[eid_node] = asabr_id
            # First mapping wins for the reverse lookup (should be 1-to-1).
            self._id_to_eid.setdefault(asabr_id, eid_node)
            logger.debug("Mapped '%s' <-> '%s' (A-SABR id=%d)",
                         eid_node, cp_name, asabr_id)

        logger.info("%d of %d requested node(s) mapped successfully.",
                    len(self._eid_to_id), len(eid_to_name))

        # CLA address map keyed by A-SABR node ID (for the link scheduler).
        self._id_to_cla_addr: dict[int, str] = {}
        for eid, cla_addr in (eid_to_cla_addr or {}).items():
            node_id = self._eid_to_id.get(eid)
            if node_id is not None:
                self._id_to_cla_addr[node_id] = cla_addr

        self._contacts = self._router.get_all_contacts()

    # ------------------------------------------------------------------
    # Lookup helpers
    # ------------------------------------------------------------------

    def lookup_id(self, eid: str) -> int | None:
        """Return the A-SABR integer node ID for a full or node-level EID."""
        return self._eid_to_id.get(_eid_node(eid))

    def lookup_eid(self, node_id: int) -> str | None:
        """Return the EID node string for an A-SABR integer node ID."""
        return self._id_to_eid.get(node_id)

    # ------------------------------------------------------------------
    # Routing
    # ------------------------------------------------------------------

    def find_next_hop(
        self,
        local_eid: str,
        src_eid: str,
        dst_eid: str,
        payload_length: int,
        lifetime_ms: int,
    ) -> str | None:
        """Compute the A-SABR next hop and return its EID node string.

        Args:
            local_eid: The EID of the node running this BDM (the forwarder).
            src_eid: The bundle's original source EID.
            dst_eid: The bundle's destination EID.
            payload_length: Bundle payload size in bytes.
            lifetime_ms: Remaining bundle lifetime in milliseconds.

        Returns:
            The EID node string of the recommended next hop, or None if no
            route exists.
        """
        local_id = self.lookup_id(local_eid)
        dst_id = self.lookup_id(dst_eid)
        src_id = self.lookup_id(src_eid)

        if local_id is None:
            logger.warning("Local EID '%s' not in node map; cannot route.", local_eid)
            return None
        if dst_id is None:
            logger.warning("Destination EID '%s' not in node map.", dst_eid)
            return None
        # src_id may be None (e.g. external originator); fall back to local.
        routing_src = src_id if src_id is not None else local_id

        curr_time = time.time()
        expiration = curr_time + lifetime_ms / 1000.0

        bundle = AsabrBundle(
            source=routing_src,
            destinations=[dst_id],
            priority=0,
            size=payload_length,
            expiration=expiration,
        )

        try:
            routing_output = self._router.route(local_id, bundle, curr_time, [])
        except Exception as exc:
            logger.error("A-SABR routing error: %s", exc)
            return None

        for contact, reachable_nodes in routing_output:
            if dst_id in reachable_nodes:
                next_hop_eid = self.lookup_eid(contact.rx_node)
                if next_hop_eid is not None:
                    logger.debug(
                        "A-SABR route: contact %d (%d->%d, %.0f-%.0f) reaches %s",
                        contact.contact_id, contact.tx_node, contact.rx_node,
                        contact.start_time, contact.end_time, dst_eid,
                    )
                    return next_hop_eid
                logger.warning(
                    "A-SABR returned rx_node %d but it has no EID mapping.",
                    contact.rx_node,
                )

        logger.info("No A-SABR route from '%s' to '%s' at t=%.0f.",
                    local_eid, dst_eid, curr_time)
        return None


# ---------------------------------------------------------------------------
# Main event loop
# ---------------------------------------------------------------------------

def run_asabr_bdm(aap2_client, bdm_router: AsabrBdmRouter) -> None:
    local_eid = aap2_client.node_eid
    logger.info("Local node EID: '%s'. Listening for dispatch events.", local_eid)

    while True:
        try:
            msg = aap2_client.receive_msg()
        except AAP2ServerDisconnected:
            logger.warning("µD3TN closed the connection.")
            sys.exit(1)
        except KeyboardInterrupt:
            logger.info("Terminated by keyboard interrupt.")
            sys.exit(130)

        msg_type = msg.WhichOneof("msg")

        if msg_type == "keepalive":
            aap2_client.send_response_status(ResponseStatus.RESPONSE_STATUS_ACK)
            continue

        if msg_type != "dispatch_event":
            logger.debug("Ignoring message with field '%s'.", msg_type)
            aap2_client.send_response_status(ResponseStatus.RESPONSE_STATUS_SUCCESS)
            continue

        event = msg.dispatch_event

        if event.reason not in VALID_DISPATCH_REASONS:
            logger.debug("Dropping bundle: dispatch reason %d.", event.reason)
            aap2_client.send_response_status(ResponseStatus.RESPONSE_STATUS_SUCCESS)
            continue

        bundle = event.bundle
        logger.info(
            "Dispatch request: src='%s' dst='%s' size=%d lifetime=%dms",
            bundle.src_eid, bundle.dst_eid,
            bundle.payload_length, bundle.lifetime_ms,
        )

        next_hop = bdm_router.find_next_hop(
            local_eid=local_eid,
            src_eid=bundle.src_eid,
            dst_eid=bundle.dst_eid,
            payload_length=bundle.payload_length,
            lifetime_ms=bundle.lifetime_ms,
        )

        if next_hop is None:
            logger.warning("No route to '%s'; dropping bundle.", bundle.dst_eid)
            aap2_client.send_response_status(ResponseStatus.RESPONSE_STATUS_SUCCESS)
            continue

        logger.info("Next hop for '%s': '%s'.", bundle.dst_eid, next_hop)
        aap2_client.send(AAPResponse(
            response_status=ResponseStatus.RESPONSE_STATUS_SUCCESS,
            dispatch_result=DispatchResult(
                next_hops=[DispatchResult.NextHopEntry(node_id=next_hop)],
            ),
        ))


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "A-SABR Bundle Dispatch Module: connects to µD3TN via AAP2, "
            "parses an A-SABR contact plan, and fulfils bundle dispatch "
            "requests using the A-SABR routing algorithm."
        ),
    )
    add_common_parser_arguments(parser)
    add_keepalive_parser_argument(parser)

    parser.add_argument(
        "contact_plan",
        type=argparse_non_empty_str,
        help="path to the A-SABR contact plan file to load into A-SABR",
    )
    parser.add_argument(
        "eid_map",
        type=argparse_non_empty_str,
        help=(
            'EID/CLA map JSON file mapping EID node strings to A-SABR node names '
            'and CLA addresses, '
            'e.g. {"dtn://gs0.dtn/": {"name": "gs0", "cla_addr": "mtcp:127.0.0.1:4224"}}'
        ),
    )
    parser.add_argument(
        "--router-type",
        default="VolCgrHybridParenting",
        metavar="TYPE",
        help="A-SABR routing algorithm to use (default: VolCgrHybridParenting)",
    )

    args = parser.parse_args()
    global logger
    logger = initialize_logger(args.verbosity)

    with open(args.eid_map) as f:
        eid_to_name, eid_to_cla_addr = _parse_eid_map(json.load(f))

    bdm_router = AsabrBdmRouter(
        args.contact_plan, args.router_type, eid_to_name, eid_to_cla_addr,
    )

    if args.tcp:
        client = AAP2TCPClient(address=args.tcp)
    else:
        client = AAP2UnixClient(address=args.socket)

    with client:
        secret = client.configure(
            agent_id=False,
            subscribe=True,
            secret=get_secret_from_args(args),
            auth_type=AuthType.AUTH_TYPE_BUNDLE_DISPATCH,
            keepalive_seconds=args.keepalive_seconds,
        )
        logger.info("Registered as BDM with µD3TN (secret: %s).", secret)

        if bdm_router._id_to_cla_addr:
            local_id = bdm_router.lookup_id(client.node_eid)
            if local_id is not None:
                if args.tcp:
                    fib_client = AAP2TCPClient(address=args.tcp)
                else:
                    fib_client = AAP2UnixClient(address=args.socket)
                with fib_client:
                    fib_client.configure(
                        agent_id=False,
                        subscribe=False,
                        secret=get_secret_from_args(args),
                        auth_type=AuthType.AUTH_TYPE_FIB_CONTROL,
                    )
                    t = threading.Thread(
                        target=_run_link_scheduler,
                        args=(
                            local_id,
                            bdm_router._contacts,
                            bdm_router._id_to_eid,
                            bdm_router._id_to_cla_addr,
                            fib_client,
                        ),
                        daemon=True,
                    )
                    t.start()
                    run_asabr_bdm(client, bdm_router)
            else:
                run_asabr_bdm(client, bdm_router)
        else:
            run_asabr_bdm(client, bdm_router)


if __name__ == "__main__":
    main()
