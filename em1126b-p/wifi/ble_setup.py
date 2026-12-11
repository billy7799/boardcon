from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import signal
import subprocess
import sys
import time

import dbus
import dbus.service
from dbus.mainloop import glib
from gi.repository import GLib

from network import Network, WiFiError, camera_ip
from protocol import HandshakeError, Session, VERSION

BLUEZ = "org.bluez"
PROPS = "org.freedesktop.DBus.Properties"
OM = "org.freedesktop.DBus.ObjectManager"
GATT = "org.bluez.Gatt"
ADV = "org.bluez.LEAdvertisement1"
ADAPTER = "org.bluez.Adapter1"
ADAPTER_PATH = "/org/bluez/hci0"
ROOT = "/com/boardcon/wifi_setup"
UUID = "1775244d-6b43-439b-877c-060f2d9bed07"
ENDPOINTS = {"prov-scan":0xff50,"prov-session":0xff51,"prov-config":0xff52,"proto-ver":0xff53}
RUNTIME = Path("/run/em1126b-wifi-setup")
STATE = Path("/var/lib/em1126b-wifi-setup")


class BadRequest(dbus.exceptions.DBusException):
    _dbus_error_name = "org.bluez.Error.Failed"


class Properties(dbus.service.Object):
    def __init__(self, bus, path, interface, values):
        super().__init__(bus,path)
        self.object_path = dbus.ObjectPath(path)
        self.interface, self.values = interface,values

    @dbus.service.method(PROPS,in_signature="s",out_signature="a{sv}")
    def GetAll(self,interface):
        if interface!=self.interface:
            raise BadRequest("Invalid interface")
        return self.values


class Description(Properties):
    def __init__(self,bus,char,name):
        super().__init__(bus,char.object_path+"/descriptor",GATT+"Descriptor1",{
            "UUID":"00002901-0000-1000-8000-00805f9b34fb",
            "Characteristic":dbus.ObjectPath(char.object_path),
            "Flags":dbus.Array(["read"],signature="s"),
        })
        self.name=name

    @dbus.service.method(GATT+"Descriptor1",in_signature="a{sv}",out_signature="ay")
    def ReadValue(self,options):
        return dbus.ByteArray(self.name.encode()[int(options.get("offset",0)):])


class Characteristic(Properties):
    def __init__(self,bus,name,tag,service):
        super().__init__(bus,service.object_path+f"/endpoint{tag:x}",GATT+"Characteristic1",{
            "UUID":f"1775{tag:04x}-6b43-439b-877c-060f2d9bed07",
            "Service":dbus.ObjectPath(service.object_path),
            # The iPhone app authenticates and encrypts provisioning through
            # ESP Security 1. Requiring GATT link pairing adds numeric comparison.
            "Flags":dbus.Array(["read","write"],signature="s"),
        })
        self.name,self.app=name,service.app

    @dbus.service.method(GATT+"Characteristic1",in_signature="a{sv}",out_signature="ay")
    def ReadValue(self,options):
        if self.name=="proto-ver":
            response=VERSION
        else:
            session=self.app.session(options,create=False)
            response=session.response.get(self.name,b"")
        return dbus.ByteArray(response[int(options.get("offset",0)):])

    @dbus.service.method(GATT+"Characteristic1",in_signature="aya{sv}",out_signature="")
    def WriteValue(self,value,options):
        if self.name=="proto-ver":
            return
        if options.get("offset",0) or len(value)>512:
            raise BadRequest("Unsupported write")
        session=self.app.session(options,create=self.name=="prov-session")
        try:
            result=session.transaction(self.name,bytes(value),self.app)
        except (TypeError,ValueError,KeyError,OverflowError) as error:
            session.response.clear()
            detail = f": {error}" if isinstance(error, HandshakeError) else ""
            print(f"Rejected provisioning request on {self.name}{detail}.", file=sys.stderr, flush=True)
            raise BadRequest("Provisioning request rejected") from None
        session.response[self.name]=result
        if self.name=="prov-session" and session.ready:
            print("iPhone provisioning session authenticated.",flush=True)


class Advertisement(Properties):
    def __init__(self,bus,name):
        super().__init__(bus,ROOT+"_advertisement",ADV,{
            "Type":"peripheral", "ServiceUUIDs":dbus.Array([UUID],signature="s"),"LocalName":name,
        })

    @dbus.service.method(ADV,in_signature="",out_signature="")
    def Release(self):
        pass


class Application(dbus.service.Object):
    def __init__(self,bus,proof):
        super().__init__(bus,ROOT)
        self.object_path = dbus.ObjectPath(ROOT)
        self.sessions={}
        self.proof=proof
        self.pool=ThreadPoolExecutor(max_workers=2)
        self.connecting=False
        self.window_end=time.monotonic()+600
        self.available=False
        self.objects=[]
        service=Properties(bus,ROOT+"/service",GATT+"Service1",{"UUID":UUID,"Primary":dbus.Boolean(True)})
        service.app=self
        self.objects.append(service)
        for name,tag in ENDPOINTS.items():
            char=Characteristic(bus,name,tag,service)
            self.objects.extend([char,Description(bus,char,name)])

    @dbus.service.method(OM,in_signature="",out_signature="a{oa{sa{sv}}}")
    def GetManagedObjects(self):
        return {item.object_path:{item.interface:item.values} for item in self.objects}

    def session(self,options,create):
        if not self.available:
            raise BadRequest("Provisioning window is closed")
        now=time.monotonic()
        self.sessions={k:v for k,v in self.sessions.items() if now-v.started<300}
        device=str(options.get("device",""))
        if not device.startswith("/org/bluez/hci0/dev_"):
            raise BadRequest("Bluetooth peer unavailable")
        if device not in self.sessions and create and len(self.sessions)<8:
            self.sessions[device]=Session(self.proof)
        if device not in self.sessions:
            raise BadRequest("No provisioning session")
        return self.sessions[device]

    def scan(self,session,blocking):
        if blocking:
            try:
                network=Network()
                session.aps=network.cached_access_points() or network.scan()
            except (dbus.DBusException,OSError,ValueError):
                session.aps=[]
            session.scan_ready=True
            print(f"Responding to iPhone scan with {len(session.aps)} APs.",flush=True)
            return
        if not session.scan_running:
            session.scan_ready=False
            session.scan_running=True
            self.pool.submit(lambda:Network().scan()).add_done_callback(
                lambda future: GLib.idle_add(self.scan_done,session,future))

    def scan_done(self,session,future):
        try:
            session.aps=future.result()
        except (dbus.DBusException,OSError,ValueError):
            session.aps=[]
        session.scan_running=False
        session.scan_ready=True

    def connect(self,session,config):
        if self.connecting:
            return False
        self.connecting=True
        aps=list(session.aps)
        self.pool.submit(lambda:Network().connect(*config,aps)).add_done_callback(
            lambda future:GLib.idle_add(self.connect_done,session,future))
        return True

    def connect_done(self,session,future):
        try:
            session.connected=future.result()
            session.state=0
            print(f"Wi-Fi configured; IPv4 {session.connected[0]}",flush=True)
            self.window_end=time.monotonic()+90
        except (WiFiError,dbus.DBusException,OSError,ValueError) as error:
            session.state=3
            session.reason=getattr(error,"reason",0)
            print("Wi-Fi configuration did not complete; existing profile kept.",file=sys.stderr,flush=True)
        finally:
            self.connecting=False


class SetupPairing:
    """Temporarily suppress system pairing while the PoP service is accepting requests."""
    def __init__(self, properties, restore_marker):
        self.properties = properties
        self.restore_marker = restore_marker

    def set_pairable(self, value):
        self.properties.Set(
            ADAPTER, "Pairable", dbus.Boolean(value, variant_level=1),
            signature="ssv", timeout=4)

    def pause(self):
        if self.properties.Get(ADAPTER, "Pairable", signature="ss", timeout=4):
            self.restore_marker.touch()
            self.set_pairable(False)
            return True
        return False

    def restore(self):
        if self.restore_marker.exists():
            self.set_pairable(True)
            self.restore_marker.unlink(missing_ok=True)


def wait_for_adapter(properties):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        try:
            if properties.Get(ADAPTER, "Powered", signature="ss", timeout=2):
                return
        except dbus.DBusException as error:
            if error.get_dbus_name() not in {
                "org.freedesktop.DBus.Error.UnknownObject",
                "org.freedesktop.DBus.Error.ServiceUnknown",
                "org.freedesktop.DBus.Error.NameHasNoOwner",
            }:
                raise
        time.sleep(0.5)
    raise RuntimeError("Bluetooth adapter did not become ready")


def main():
    glib.threads_init()
    glib.DBusGMainLoop(set_as_default=True)
    bus=dbus.SystemBus()
    adapter=bus.get_object(BLUEZ,ADAPTER_PATH,introspect=False)
    properties=dbus.Interface(adapter,PROPS)
    wait_for_adapter(properties)
    app=Application(bus,Path("/etc/em1126b-wifi-setup/setup-code").read_bytes().strip())
    suffix=Path("/etc/machine-id").read_text().strip()[-3:].upper()
    name=f"PROV_{suffix}"
    adv=Advertisement(bus,name)
    gat=dbus.Interface(adapter,"org.bluez.GattManager1")
    advertising=dbus.Interface(adapter,"org.bluez.LEAdvertisingManager1")
    loop=GLib.MainLoop()
    active=False
    registered=False
    address=camera_ip()
    options=dbus.Dictionary({},signature="sv")
    pairing=SetupPairing(properties,STATE/"restore-pairable")
    pairing.restore()

    def advertised():
        try:
            # Some controllers reject a new connectable advertisement while
            # Pairable is false. Change it only after advertising starts.
            pairing.pause()
        except (dbus.DBusException,OSError) as error:
            failed(error)
            return
        app.available=True
        print(f"BLE setup ready: {name}; system pairing suppressed",flush=True)

    def adapter_changed(interface, changed, invalidated):
        if not app.available or interface != ADAPTER or not changed.get("Pairable"):
            return
        try:
            if pairing.pause():
                print("Suppressed system pairing again during BLE setup.",flush=True)
        except (dbus.DBusException,OSError) as error:
            failed(error)

    def tick():
        nonlocal active,address
        trigger=RUNTIME/"reopen"
        if trigger.exists():
            trigger.unlink()
            app.window_end=time.monotonic()+600
        current_ip=camera_ip()
        if current_ip and current_ip!=address:
            address=current_ip
            app.pool.submit(subprocess.run,["/opt/em1126b-wifi-setup/refresh_camera.sh"],timeout=30)
        else:
            address=current_ip
        enabled = (time.monotonic() < app.window_end or current_ip is None or app.connecting)
        if enabled and not active:
            active=True
            advertising.RegisterAdvertisement(
                adv.object_path,options,signature="oa{sv}",timeout=6,
                reply_handler=advertised,error_handler=failed)
        elif not enabled and active:
            active=False
            app.available=False
            advertising.UnregisterAdvertisement(
                adv.object_path,signature="o",timeout=6,reply_handler=pairing.restore,
                error_handler=failed)
        return True

    def failed(error):
        detail = error.get_dbus_name() if isinstance(error,dbus.DBusException) else type(error).__name__
        print(f"BlueZ registration failed: {detail}",file=sys.stderr,flush=True)
        loop.quit()

    def started():
        nonlocal registered
        registered=True
        tick()
        GLib.timeout_add_seconds(3,tick)

    def registration_deadline():
        if not registered:
            print("BlueZ did not register the provisioning service; retrying.",file=sys.stderr,flush=True)
            loop.quit()
        return GLib.SOURCE_REMOVE

    gat.RegisterApplication(
        app.object_path,options,signature="oa{sv}",timeout=6,
        reply_handler=started,error_handler=failed)
    bus.add_signal_receiver(
        adapter_changed, signal_name="PropertiesChanged", dbus_interface=PROPS,
        bus_name=BLUEZ, path=ADAPTER_PATH)
    GLib.timeout_add_seconds(10,registration_deadline)
    for sig in (signal.SIGTERM,signal.SIGINT):
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT,sig,loop.quit)
    try:
        loop.run()
    finally:
        try:
            pairing.restore()
        except (dbus.DBusException,OSError):
            print("Unable to restore Bluetooth pairing state.",file=sys.stderr,flush=True)


if __name__=="__main__":
    main()
