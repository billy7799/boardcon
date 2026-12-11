import ipaddress
import subprocess
import time
import uuid

import dbus

NM = "org.freedesktop.NetworkManager"
PROPS = "org.freedesktop.DBus.Properties"
DEVICE = NM + ".Device"
WIFI = DEVICE + ".Wireless"


class WiFiError(Exception):
    def __init__(self, reason=0):
        self.reason = reason


class Network:
    def __init__(self):
        self.bus = dbus.SystemBus(private=True)
        self.nm = self.interface("/org/freedesktop/NetworkManager", NM)
        self.path = self.nm.GetDeviceByIpIface("wlan0")

    def interface(self, path, interface):
        return dbus.Interface(self.bus.get_object(NM, path), interface)

    def prop(self, path, interface, key):
        return self.interface(path, PROPS).Get(interface,key)

    def info(self, path):
        raw = self.interface(path, PROPS).GetAll(NM + ".AccessPoint")
        ssid = bytes(raw["Ssid"])
        freq = int(raw["Frequency"])
        channel = 14 if freq == 2484 else (freq-2407)//5 if freq<2500 else (freq-5000)//5
        security = int(raw["WpaFlags"]) | int(raw["RsnFlags"])
        auth = (7 if security&0x100 else 6) if security&0x400 else (
            3 if security&0x100 and raw["RsnFlags"] else (
            2 if security&0x100 else 0 if not (raw["Flags"]&1) else None))
        bssid = bytes.fromhex(str(raw["HwAddress"]).replace(":",""))
        return ssid,channel,int(raw["Strength"])-100,bssid,auth

    def scan(self):
        old = int(self.prop(self.path,WIFI,"LastScan"))
        try:
            self.interface(self.path,WIFI).RequestScan(dbus.Dictionary({},signature="sv"))
            for _ in range(20):
                if int(self.prop(self.path,WIFI,"LastScan")) != old:
                    break
                time.sleep(.25)
        except dbus.DBusException:
            pass
        return self.cached_access_points()

    def cached_access_points(self):
        found = {}
        for path in self.interface(self.path,WIFI).GetAllAccessPoints():
            try:
                row = self.info(path)
            except (dbus.DBusException,ValueError):
                continue
            if row[0] and row[4] is not None and (row[0] not in found or found[row[0]][2]<row[2]):
                found[row[0]] = row
        return sorted(found.values(),key=lambda row:row[2],reverse=True)[:32]

    def connect(self, ssid, password, aps):
        visible = next((ap for ap in aps if ap[0]==ssid),None)
        if visible and bool(visible[4])!=bool(password):
            raise WiFiError()
        checkpoint = self.nm.CheckpointCreate(
            dbus.Array([self.path],signature="o"),dbus.UInt32(40),dbus.UInt32(2))
        done = False
        try:
            config = {
                "connection": {"id": "BLE " + ssid.decode("utf-8","replace"), "uuid": str(uuid.uuid4()),
                               "type": "802-11-wireless", "interface-name":"wlan0",
                               "autoconnect":False,"autoconnect-priority":dbus.Int32(50)},
                "802-11-wireless": {"ssid":dbus.ByteArray(ssid),"mode":"infrastructure",
                                    "hidden":visible is None},
                "ipv4":{"method":"auto"},
                "ipv6":{"method":"auto"},
            }
            if password:
                config["802-11-wireless-security"]={
                    "key-mgmt":"sae" if visible and visible[4]==6 else "wpa-psk", "psk":password}
            profile,active,_=self.nm.AddAndActivateConnection2(
                config,self.path,dbus.ObjectPath("/"),{"persist":"memory"})
            del config
            addr = None
            for _ in range(55):
                state=self.prop(active,NM+".Connection.Active","State")
                if state==2:
                    ipconfig=self.prop(active,NM+".Connection.Active","Ip4Config")
                    if ipconfig!="/":
                        for ip in self.prop(ipconfig,NM+".IP4Config","AddressData"):
                            addr = str(ip["address"])
                            if not ipaddress.IPv4Address(addr).is_link_local:
                                break
                        else:
                            addr=None
                    if addr:
                        break
                if state in (3,4):
                    break
                time.sleep(.5)
            if addr is None:
                reason = int(self.prop(self.path,DEVICE,"StateReason")[1])
                raise WiFiError(1 if reason==53 else 0)
            actual = self.info(self.prop(self.path,WIFI,"ActiveAccessPoint"))
            if actual[0]!=ssid:
                raise WiFiError(1)
            connection=self.interface(profile,NM+".Settings.Connection")
            saved=connection.GetSettings()
            saved["connection"]["autoconnect"]=dbus.Boolean(True)
            if password:
                saved["802-11-wireless-security"]["psk"]=dbus.String(password)
            connection.Update(saved)
            self.nm.CheckpointDestroy(checkpoint)
            done=True
            return addr,ssid,(actual[4] or 0),actual[3],actual[1]
        finally:
            if not done:
                try:
                    self.nm.CheckpointRollback(checkpoint)
                except dbus.DBusException:
                    pass


def camera_ip():
    for name in ("wlan0","end0"):
        p=subprocess.run(["ip","-o","-4","addr","show","dev",name,"scope","global"],
                         text=True,capture_output=True,timeout=3)
        for line in p.stdout.splitlines():
            host=line.split()[3].split("/")[0]
            try:
                if not ipaddress.IPv4Address(host).is_link_local:
                    return host
            except ValueError:
                pass
    return None
