"""Delete one empty leftover VCN (and only that VCN) in the tenancy root compartment.

Order matters (learned from the console's 409 failure on 2026-12-07):
  1. refuse if any VNIC is attached to its subnets (means an instance exists)
  2. delete its subnets
  3. strip internet-gateway rules out of its route tables (the default table
     cannot be deleted on its own, so only its rules are removed)
  4. delete its internet gateways
  5. delete the VCN itself (default route table / security list / DHCP go with it)

Target VCN comes from env VCN_NAME (workflow_dispatch input, default
vcn-20261201-0044). Nothing else is touched.

2026-12-07 fix: OCI deletes internet gateways so fast that the first
GET after delete can already 404. wait_until's succeed_on_not_found only
covers 404s during polling, not the initial GET that is evaluated as the
call argument, so every wait is wrapped to treat a 404 as "already gone".
"""

import os
import sys

import oci

VCN_NAME = os.environ.get("VCN_NAME", "vcn-20261201-0044")


def fail(msg):
    print("ERROR: " + msg, flush=True)
    sys.exit(1)


def wait_terminated(client, getter, label, max_wait_seconds=300):
    """Wait until a deleted resource is TERMINATED; a 404 means it is gone."""
    try:
        oci.wait_until(
            client, getter(),
            "lifecycle_state", "TERMINATED",
            max_wait_seconds=max_wait_seconds, succeed_on_not_found=True,
        )
    except oci.exceptions.ServiceError as e:
        if e.status == 404:
            print("%s already gone (404), treating as terminated." % label)
        else:
            raise
    print("%s terminated." % label)


def main():
    config = oci.config.from_file("~/.oci/config")
    compartment_id = config["tenancy"]
    network = oci.core.VirtualNetworkClient(config)
    compute = oci.core.ComputeClient(config)

    vcns = network.list_vcns(compartment_id, display_name=VCN_NAME).data
    if not vcns:
        print("VCN %s not found, nothing to do." % VCN_NAME)
        return
    if len(vcns) > 1:
        fail("More than one VCN named %s, refusing to guess." % VCN_NAME)
    vcn = vcns[0]
    print("Found VCN %s (%s) state=%s" % (vcn.display_name, vcn.id, vcn.lifecycle_state))
    if vcn.lifecycle_state == "TERMINATED":
        print("Already terminated, nothing to do.")
        return
    vcn_id = vcn.id

    subnets = network.list_subnets(compartment_id, vcn_id=vcn_id).data
    for subnet in subnets:
        attachments = compute.list_vnic_attachments(
            compartment_id, subnet_id=subnet.id
        ).data
        if attachments:
            fail(
                "Subnet %s has %d VNIC attachment(s), refusing to delete."
                % (subnet.display_name, len(attachments))
            )

    for subnet in subnets:
        print("Deleting subnet %s ..." % subnet.display_name)
        network.delete_subnet(subnet.id)
        wait_terminated(
            network, lambda: network.get_subnet(subnet.id),
            "Subnet %s" % subnet.display_name,
        )

    route_tables = network.list_route_tables(compartment_id, vcn_id=vcn_id).data
    for rt in route_tables:
        keep = [
            r for r in rt.route_rules
            if not (r.network_entity_id or "").startswith("ocid1.internetgateway")
        ]
        if len(keep) != len(rt.route_rules):
            print("Removing %d internet-gateway rule(s) from route table %s ..."
                  % (len(rt.route_rules) - len(keep), rt.display_name))
            network.update_route_table(
                rt.id,
                oci.core.models.UpdateRouteTableDetails(route_rules=keep),
            )

    gateways = network.list_internet_gateways(compartment_id, vcn_id=vcn_id).data
    for gw in gateways:
        print("Deleting internet gateway %s ..." % gw.display_name)
        network.delete_internet_gateway(gw.id)
        wait_terminated(
            network, lambda: network.get_internet_gateway(gw.id),
            "Internet gateway %s" % gw.display_name,
        )

    print("Deleting VCN %s ..." % VCN_NAME)
    network.delete_vcn(vcn_id)
    wait_terminated(
        network, lambda: network.get_vcn(vcn_id),
        "VCN %s" % VCN_NAME, max_wait_seconds=600,
    )


if __name__ == "__main__":
    main()
