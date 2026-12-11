from pathlib import Path
import ipaddress
import os
import subprocess


def camera_address():
    for dev in ("end0", "wlan0"):
        result=subprocess.run(["ip","-o","-4","addr","show","dev",dev,"scope","global"],
                              capture_output=True,text=True,timeout=3)
        for line in result.stdout.splitlines():
            addr=ipaddress.IPv4Address(line.split()[3].split("/")[0])
            if not addr.is_link_local:
                return str(addr)
    raise RuntimeError("Waiting for a LAN IPv4 address")


def wait_for_address_change(address, stop, interval=2):
    """Return the next usable address, ignoring temporary lease loss."""
    while not stop.wait(interval):
        try:
            current = camera_address()
        except (OSError, RuntimeError, subprocess.SubprocessError):
            continue
        if current != address:
            return current
    return None


def web_certificate(directory, address):
    ca=directory/"settings-cert.pem"
    root_key=directory/"settings-key.pem"
    if address=="192.168.0.107":
        return ca,root_key
    cert=directory/"settings-lan-cert.pem"
    key=directory/"settings-lan-key.pem"
    stamp=directory/"settings-lan-ip"
    if cert.is_file() and key.is_file() and stamp.is_file() and stamp.read_text().strip()==address:
        return cert,key
    temp=directory/".lan-certificate"
    temp.mkdir(mode=0o700,exist_ok=True)
    conf=temp/"extensions.cnf"
    conf.write_text(f"basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\n"
                    f"extendedKeyUsage=serverAuth\nsubjectAltName=IP:{address}\n")
    def openssl(*args):
        subprocess.run(["openssl",*args],check=True,timeout=12,capture_output=True)
    request=temp/"server.csr"
    new_key=temp/"server.key"
    new_cert=temp/"server.pem"
    openssl("req","-new","-newkey","ec","-pkeyopt","ec_paramgen_curve:prime256v1",
            "-nodes","-subj",f"/CN={address}","-keyout",str(new_key),"-out",str(request))
    openssl("x509","-req","-in",str(request),"-CA",str(ca),"-CAkey",str(root_key),
            "-set_serial","0x"+os.urandom(16).hex(),"-days","365","-sha256",
            "-extfile",str(conf),"-out",str(new_cert))
    os.chmod(new_key,0o600)
    new_key.replace(key)
    new_cert.replace(cert)
    stamp.write_text(address+"\n")
    request.unlink()
    conf.unlink()
    temp.rmdir()
    return cert,key
