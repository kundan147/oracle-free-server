"""Keep trying to create the Always Free ARM server (VM.Standard.A1.Flex, Ubuntu 24.04) until Oracle has capacity.
Step 1: each round asks for 4 OCPU / 24 GB (the free max) first, then 2 OCPU / 12 GB (easier to get). Step 2: if it got the small one, keep trying to resize it to 4 OCPU / 24 GB. Creates the network (VCN, internet gateway, public subnet, open ports 22/80/443) once if missing.
Run:  python get_free_server.py      (light: one API call per minute; stops by itself when the server exists)
"""
import os, sys, time, datetime as dt
import oci

HERE = os.path.dirname(os.path.abspath(__file__))
cfg = oci.config.from_file(os.environ.get("OCI_CONFIG") or os.path.join(HERE, "oci_config")); TEN = cfg["tenancy"]
idc, vnc, cc = oci.identity.IdentityClient(cfg), oci.core.VirtualNetworkClient(cfg), oci.core.ComputeClient(cfg)
NAME, OCPU, MEM, BOOT = "tricky-tank-server", 2, 12, 100
FULL_OCPU, FULL_MEM = 4, 24
SSH = (os.environ.get("SSH_PUBKEY") or open(os.path.join(HERE, "oracle_key.pub")).read()).strip()
T0 = time.time()
log = lambda *a: print(dt.datetime.now().strftime("%H:%M:%S"), *a, flush=True)

def network():
    vcns = [v for v in vnc.list_vcns(TEN).data if v.display_name == "tricky-tank-vcn" and v.lifecycle_state == "AVAILABLE"]
    if vcns: vcn = vcns[0]
    else:
        vcn = vnc.create_vcn(oci.core.models.CreateVcnDetails(compartment_id=TEN, cidr_blocks=["10.0.0.0/16"], display_name="tricky-tank-vcn", dns_label="trickytank")).data
        oci.wait_until(vnc, vnc.get_vcn(vcn.id), "lifecycle_state", "AVAILABLE")
        log("created VCN")
    igs = vnc.list_internet_gateways(TEN, vcn_id=vcn.id).data
    ig = igs[0] if igs else vnc.create_internet_gateway(oci.core.models.CreateInternetGatewayDetails(compartment_id=TEN, vcn_id=vcn.id, is_enabled=True, display_name="tt-igw")).data
    rt = vnc.get_route_table(vcn.default_route_table_id).data
    if not any(r.destination == "0.0.0.0/0" for r in rt.route_rules):
        vnc.update_route_table(rt.id, oci.core.models.UpdateRouteTableDetails(route_rules=rt.route_rules + [oci.core.models.RouteRule(destination="0.0.0.0/0", destination_type="CIDR_BLOCK", network_entity_id=ig.id)]))
    sl = vnc.get_security_list(vcn.default_security_list_id).data
    have = {(r.tcp_options.destination_port_range.min if r.tcp_options and r.tcp_options.destination_port_range else None) for r in sl.ingress_security_rules}
    rules = list(sl.ingress_security_rules)
    for p in (22, 80, 443):
        if p not in have: rules.append(oci.core.models.IngressSecurityRule(protocol="6", source="0.0.0.0/0", tcp_options=oci.core.models.TcpOptions(destination_port_range=oci.core.models.PortRange(min=p, max=p))))
    if len(rules) != len(sl.ingress_security_rules): vnc.update_security_list(sl.id, oci.core.models.UpdateSecurityListDetails(ingress_security_rules=rules))
    subs = [s for s in vnc.list_subnets(TEN, vcn_id=vcn.id).data if s.display_name == "tt-public"]
    if subs: return subs[0]
    sub = vnc.create_subnet(oci.core.models.CreateSubnetDetails(compartment_id=TEN, vcn_id=vcn.id, cidr_block="10.0.0.0/24", display_name="tt-public", dns_label="pub", prohibit_public_ip_on_vnic=False)).data
    oci.wait_until(vnc, vnc.get_subnet(sub.id), "lifecycle_state", "AVAILABLE"); log("created public subnet"); return sub

def image_id():
    ims = cc.list_images(TEN, operating_system="Canonical Ubuntu", operating_system_version="24.04", shape="VM.Standard.A1.Flex", sort_by="TIMECREATED", sort_order="DESC").data
    if not ims: raise SystemExit("no Ubuntu 24.04 ARM image found")
    return ims[0].id

def existing():
    for i in cc.list_instances(TEN, display_name=NAME).data:
        if i.lifecycle_state not in ("TERMINATED", "TERMINATING"): return i

def public_ip(inst):
    for a in cc.list_vnic_attachments(TEN, instance_id=inst.id).data:
        v = vnc.get_vnic(a.vnic_id).data
        if v.public_ip: return v.public_ip

def wait_auth():
    # a brand-new API key takes a few minutes to reach every Oracle service
    for _ in range(40):
        try: vnc.list_vcns(TEN); cc.list_instances(TEN); return
        except oci.exceptions.ServiceError as e:
            if e.status != 401: raise
            log("API key not active everywhere yet, waiting 30 s"); time.sleep(30)
    raise SystemExit("API key still not accepted after 20 min")

if __name__ == "__main__":
    wait_auth()
    inst = existing()
    if not inst:
        sub, img = network(), image_id()
        ads = [a.name for a in idc.list_availability_domains(TEN).data]
        details = lambda ad, ocpu, mem: oci.core.models.LaunchInstanceDetails(
            compartment_id=TEN, availability_domain=ad, display_name=NAME, shape="VM.Standard.A1.Flex",
            shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(ocpus=ocpu, memory_in_gbs=mem),
            source_details=oci.core.models.InstanceSourceViaImageDetails(image_id=img, boot_volume_size_in_gbs=BOOT),
            create_vnic_details=oci.core.models.CreateVnicDetails(subnet_id=sub.id, assign_public_ip=True),
            metadata={"ssh_authorized_keys": SSH})
        n = 0
        while not inst:
            for ad in ads:
                # full free size first; if Oracle has no room for it, ask for the smaller one in the same round
                for ocpu, mem in ((FULL_OCPU, FULL_MEM), (OCPU, MEM)):
                    n += 1
                    try:
                        inst = cc.launch_instance(details(ad, ocpu, mem)).data; log(f"LAUNCHED {ocpu} OCPU / {mem} GB on try {n} in {ad}"); break
                    except oci.exceptions.ServiceError as e:
                        msg = (e.message or "")[:90]
                        if "capacity" in msg.lower() or e.status in (401, 429, 500, 503): log(f"try {n} ({ocpu} OCPU): {msg}")
                        else: raise
                if inst: break
            if not inst:
                if os.environ.get("ONE_ROUND"): log("no capacity this round"); sys.exit(0)
                if os.environ.get("MAX_MINUTES") and time.time() - T0 > 60 * float(os.environ["MAX_MINUTES"]): log("time box over, handing off to the next run"); sys.exit(0)
                time.sleep(90)
    log("waiting for the server to start...")
    oci.wait_until(cc, cc.get_instance(inst.id), "lifecycle_state", "RUNNING", max_wait_seconds=1200)
    ip = public_ip(inst); log("SERVER READY", ip, "-", inst.shape_config.ocpus if inst.shape_config else "?", "OCPU")
    open(os.path.join(HERE, "small_server_ip.txt"), "w").write(ip or "")
    # step 2: grow to the full free size; the server keeps running (a short reboot happens when the resize succeeds)
    n = 0
    while True:
        inst = cc.get_instance(inst.id).data
        if inst.shape_config and inst.shape_config.ocpus >= FULL_OCPU:
            log("FULL SIZE", inst.shape_config.ocpus, "OCPU", inst.shape_config.memory_in_gbs, "GB", ip)
            open(os.path.join(HERE, "server_ip.txt"), "w").write(ip or ""); break
        if inst.lifecycle_state == "RUNNING":
            n += 1
            try:
                cc.update_instance(inst.id, oci.core.models.UpdateInstanceDetails(shape_config=oci.core.models.UpdateInstanceShapeConfigDetails(ocpus=FULL_OCPU, memory_in_gbs=FULL_MEM)))
                log(f"RESIZE ACCEPTED on try {n}, waiting..."); time.sleep(120); continue
            except oci.exceptions.ServiceError as e:
                msg = (e.message or "")[:90]
                if "capacity" in msg.lower() or e.status in (401, 409, 429, 500, 503): log(f"resize try {n}: {msg}")
                else: raise
        if os.environ.get("ONE_ROUND"): sys.exit(0)
        if os.environ.get("MAX_MINUTES") and time.time() - T0 > 60 * float(os.environ["MAX_MINUTES"]): log("time box over, handing off to the next run"); sys.exit(0)
        time.sleep(90)
