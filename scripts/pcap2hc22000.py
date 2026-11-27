#!/usr/bin/env python3
"""
pcap2hc22000.py - Convert a pcap/pcapng capture containing WPA/WPA2 handshakes
and/or PMKIDs into hashcat's 22000 hash format, without needing hcxtools/WSL.

Requires: scapy  (pip install scapy)
Works on plain Windows Python - scapy only needs libpcap/Npcap for live
capture, not for reading existing pcap files, so no extra drivers are needed
just to parse a file.

Usage:
    python pcap2hc22000.py capture.pcapng
    python pcap2hc22000.py cap1.pcap cap2.pcapng cap3.pcap
    python pcap2hc22000.py captures/*.pcap        (shell-expanded glob)
    python pcap2hc22000.py captures/              (a directory: all .pcap/.pcapng/.cap inside)
    python pcap2hc22000.py captures/ -o results   (custom output directory, default: "output")

ESSIDs and handshake fragments for the same (BSSID, station) pair are
combined across all input files, so a PMKID seen in one capture and a
handshake fragment seen in another for the same network will still line up.

Instead of one combined file, a separate .hc22000 file is written per
found network/station signature into the output directory, named from the
SSID (falling back to the BSSID if the SSID is unknown/hidden) and the
source capture file it was first seen in, e.g.:
    output/capture1_MyHomeWiFi.hc22000
    output/capture2_AA11BB22CC33.hc22000

Notes / limitations:
  - Extracts PMKID from EAPOL message 1 when the AP includes it (type 01 hash).
  - Extracts full 4-way-handshake pairs (M1+M2 or M1+M4) for type 02 hashes.
  - This covers the common cases hcxpcapngtool handles, but hcxpcapngtool's
    C implementation has many more edge cases (retransmissions, nonce
    corrections, WPA3/SAE, etc). For anything that doesn't crack, cross-check
    against a real hcxpcapngtool build if you can get one running.
"""

import argparse
import glob
import os
import struct
import sys
from collections import defaultdict

try:
    from scapy.all import rdpcap, Dot11, Dot11Beacon, Dot11Elt, EAPOL, Raw
except ImportError:
    sys.exit("This script needs scapy: pip install scapy")


def mac_to_hex(mac: str) -> str:
    return mac.replace(":", "").lower()


def parse_eapol_key(raw: bytes):
    """Parse the fixed fields of an EAPOL-Key frame (802.1X-2004 layout)."""
    if len(raw) < 97:
        return None
    # raw starts at the EAPOL header (version, type, length, ...)
    # EAPOL header: ver(1) type(1) length(2) -> 4 bytes, then EAPOL-Key body
    descr_type = raw[4]
    key_info = struct.unpack(">H", raw[5:7])[0]
    key_nonce = raw[17:49]
    key_mic = raw[81:97]
    # key data length is at offset 97-99, key data follows
    key_data_len = struct.unpack(">H", raw[97:99])[0]
    key_data = raw[99:99 + key_data_len]

    install = (key_info >> 6) & 1
    ack = (key_info >> 7) & 1
    mic_flag = (key_info >> 8) & 1
    keyver = key_info & 0x7

    if ack and not mic_flag:
        msg = 1
    elif mic_flag and not install and not ack:
        msg = 2
    elif mic_flag and install and ack:
        msg = 3
    elif mic_flag and not ack:
        msg = 4
    else:
        msg = 0

    return {
        "msg": msg,
        "keyver": keyver,
        "nonce": key_nonce,
        "mic": key_mic,
        "mic_present": mic_flag == 1,
        "key_data": key_data,
        "full": raw,
    }


def extract_pmkid(key_data: bytes):
    """Look for the RSN PMKID KDE (OUI 00-0F-AC, type 4) inside EAPOL key data."""
    i = 0
    while i + 2 <= len(key_data):
        if key_data[i] != 0xDD:  # vendor-specific IE tag
            break
        ie_len = key_data[i + 1]
        ie = key_data[i + 2:i + 2 + ie_len]
        if len(ie) >= 4 and ie[0:3] == b"\x00\x0f\xac" and ie[3] == 4:
            pmkid = ie[4:20]
            if len(pmkid) == 16:
                return pmkid
        i += 2 + ie_len
    return None


def safe_filename_part(s: str, fallback: str) -> str:
    """Sanitize a string (e.g. SSID) for use in a filename."""
    s = s.strip()
    if not s:
        return fallback
    keep = []
    for ch in s:
        if ch.isalnum() or ch in "-_.":
            keep.append(ch)
        else:
            keep.append("_")
    cleaned = "".join(keep).strip("_")
    return cleaned or fallback


def resolve_inputs(paths):
    """Expand directories and unresolved globs into a flat list of capture files."""
    files = []
    for p in paths:
        if os.path.isdir(p):
            for ext in ("*.pcap", "*.pcapng", "*.cap"):
                files.extend(sorted(glob.glob(os.path.join(p, ext))))
        elif any(ch in p for ch in "*?[") and not os.path.exists(p):
            # shell didn't expand it (e.g. quoted on Windows) - expand ourselves
            files.extend(sorted(glob.glob(p)))
        else:
            files.append(p)
    # de-dupe while preserving order
    seen = set()
    out = []
    for f in files:
        if f not in seen:
            seen.add(f)
            out.append(f)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("pcap", nargs="+", help="one or more .pcap/.pcapng files, or a directory of them")
    ap.add_argument("-o", "--output", default="output", help="output directory (default: output)")
    args = ap.parse_args()

    input_files = resolve_inputs(args.pcap)
    if not input_files:
        sys.exit("No capture files found for the given input(s).")

    essids = {}          # bssid_hex -> essid bytes
    handshakes = defaultdict(dict)   # (bssid, sta) -> {1: info, 2: info, 3: info, 4: info}
    pmkids = {}           # (bssid, sta) -> pmkid bytes
    source_file = {}      # (bssid, sta) -> name of the capture file it was first seen in

    for fname in input_files:
        print(f"Reading {fname} ...")
        try:
            packets = rdpcap(fname)
        except Exception as e:
            print(f"  skipped ({e})")
            continue

        for pkt in packets:
            if pkt.haslayer(Dot11Beacon) or (pkt.haslayer(Dot11) and pkt.type == 0 and pkt.subtype in (5, 8)):
                if pkt.haslayer(Dot11Elt):
                    bssid = pkt[Dot11].addr3
                    elt = pkt.getlayer(Dot11Elt)
                    while elt:
                        if elt.ID == 0:  # SSID
                            essids[mac_to_hex(bssid)] = elt.info
                            break
                        elt = elt.payload.getlayer(Dot11Elt)

            if pkt.haslayer(EAPOL) and pkt.haslayer(Dot11):
                dot11 = pkt[Dot11]
                # to-DS / from-DS tells us which side is AP vs station
                if dot11.FCfield & 0x1:      # to-DS: STA -> AP
                    sta, bssid = dot11.addr2, dot11.addr1
                elif dot11.FCfield & 0x2:    # from-DS: AP -> STA
                    bssid, sta = dot11.addr2, dot11.addr1
                else:
                    continue

                raw = bytes(pkt[EAPOL])
                info = parse_eapol_key(raw)
                if not info:
                    continue

                key = (mac_to_hex(bssid), mac_to_hex(sta))
                source_file.setdefault(key, os.path.splitext(os.path.basename(fname))[0])

                if info["msg"] == 1:
                    pmkid = extract_pmkid(info["key_data"])
                    if pmkid:
                        pmkids[key] = pmkid

                if info["msg"] in (1, 2, 3, 4):
                    handshakes[key][info["msg"]] = info

    lines_by_key = defaultdict(list)   # (bssid, sta) -> [hash line, ...]

    # --- PMKID (type 01) hashes ---
    for (bssid, sta), pmkid in pmkids.items():
        essid = essids.get(bssid, b"").hex()
        lines_by_key[(bssid, sta)].append(f"WPA*01*{pmkid.hex()}*{bssid}*{sta}*{essid}***")

    # --- Full handshake (type 02) hashes ---
    for (bssid, sta), msgs in handshakes.items():
        essid = essids.get(bssid, b"")
        if 1 in msgs and 2 in msgs:
            m1, m2 = msgs[1], msgs[2]
            anonce = m1["nonce"]
            eapol_frame = bytearray(m2["full"])
            # zero out the MIC field (offset 81, 16 bytes) before hashing
            eapol_frame[81:97] = b"\x00" * 16
            mic = m2["mic"].hex()
            lines_by_key[(bssid, sta)].append(
                f"WPA*02*{mic}*{bssid}*{sta}*{essid.hex()}*{anonce.hex()}*"
                f"{bytes(eapol_frame).hex()}*00"
            )
        elif 1 in msgs and 4 in msgs:
            m1, m4 = msgs[1], msgs[4]
            anonce = m1["nonce"]
            eapol_frame = bytearray(m4["full"])
            eapol_frame[81:97] = b"\x00" * 16
            mic = m4["mic"].hex()
            lines_by_key[(bssid, sta)].append(
                f"WPA*02*{mic}*{bssid}*{sta}*{essid.hex()}*{anonce.hex()}*"
                f"{bytes(eapol_frame).hex()}*01"
            )

    if not lines_by_key:
        print("No PMKIDs or complete handshakes found across the given capture(s).")
        return

    os.makedirs(args.output, exist_ok=True)
    print(f"Writing signature files to {args.output}/ ...")
    
    used_names = set()
    written = 0
    for (bssid, sta), sig_lines in lines_by_key.items():
        unique_lines = list(dict.fromkeys(sig_lines))  # de-dupe within this signature

        essid_bytes = essids.get(bssid, b"")
        try:
            ssid_text = essid_bytes.decode("utf-8")
        except UnicodeDecodeError:
            ssid_text = ""
        name_part = safe_filename_part(ssid_text, fallback=bssid)

        src = source_file.get((bssid, sta), "capture")
        base_name = f"{src}_{name_part}"

        # avoid collisions (e.g. same SSID seen with different stations)
        filename = f"{base_name}.hc22000"
        n = 2
        while filename in used_names:
            filename = f"{base_name}_{n}.hc22000"
            n += 1
        used_names.add(filename)

        out_path = os.path.join(args.output, filename)
        with open(out_path, "w") as f:
            f.write("\n".join(unique_lines) + "\n")

        print(f"  {out_path}  ({len(unique_lines)} hash line(s))")
        written += 1

    print(f"Read {len(input_files)} file(s); wrote {written} signature file(s) to {args.output}/")


if __name__ == "__main__":
    main()
