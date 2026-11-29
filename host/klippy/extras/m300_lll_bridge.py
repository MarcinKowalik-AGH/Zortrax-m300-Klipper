# SPDX-License-Identifier: GPL-3.0-or-later
"""Optional M300-facing LLL bridge. No blocking I/O in OLED or primary reactor."""
import json
import logging
import math
import os
import socket
import threading
import time
from .m300_lll_policy import MotionWindow, manual_allowed, MANUAL_MODES

class LLLBridge:
    def __init__(self, config):
        self.printer = config.get_printer()
        self.reactor = self.printer.get_reactor()
        self.gcode = self.printer.lookup_object("gcode")
        self.path = os.path.expanduser(config.get("socket_path", "~/lll-plus/run/klippy.sock"))
        self.lock = threading.Lock()
        self.done = threading.Event()
        self.snapshot = {}
        self.updated = 0.
        self.link_epoch = 0
        self.manual_until = 0.
        self.io_error = "Not connected"
        self.command_error = ""
        self.pending = None
        self.inflight = False
        self.mode = "OFF"
        self.desired = ("OFF", False)
        self.buffer = self.mdm = None
        self.window = MotionWindow()
        self.pausing = False
        self.pause_retry_after = 0.
        self.mdm_absent_since = None
        self.ready = False
        self.timer = self.reactor.register_timer(self._tick)
        self.printer.register_event_handler("klippy:ready", self._ready)
        for event in ("klippy:shutdown", "klippy:disconnect", "gcode:request_restart"):
            self.printer.register_event_handler(event, self._stop)

    def _ready(self):
        self.ready = True
        self.extruder = self.printer.lookup_object("extruder")
        self.main_mcu = self.printer.lookup_object("mcu")
        threading.Thread(target=self._worker, name="m300-lll-link", daemon=True).start()
        self.reactor.update_timer(self.timer, self.reactor.NOW)

    def _stop(self,*args):
        self.ready = False
        self.done.set()
        with self.lock:
            self.pending = None
            self.desired = ("OFF", False)
        self.reactor.update_timer(self.timer, self.reactor.NEVER)

    @staticmethod
    def _rpc(sock, method, params):
        sock.sendall(json.dumps({"id":1,"method":method,"params":params}).encode()+b"\x03")
        buf = bytearray()
        while b"\x03" not in buf:
            data = sock.recv(16384)
            if not data:
                raise OSError("LLL socket closed")
            buf.extend(data)
            if len(buf)>262144:
                raise OSError("Oversized LLL response")
        response=json.loads(bytes(buf).split(b"\x03",1)[0])
        if response.get("id") != 1 or "error" in response:
            raise ValueError(str(response.get("error","Invalid LLL response")))
        return response["result"]

    def _worker(self):
        # Each iteration opens an isolated Unix-domain connection; it never
        # touches Klippy reactor objects. Failed commands are not replayed.
        while not self.done.is_set():
            command = None
            try:
                with self.lock:
                    mode,auto=self.desired
                    command,self.pending=self.pending,None
                    self.inflight=command is not None
                with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as sock:
                    sock.settimeout(.35)
                    sock.connect(self.path)
                    self._rpc(sock,"gcode/script",{"script":"LLL_HEARTBEAT MODE=%s AUTO=%d"%(mode,auto)})
                    if command:
                        try:
                            self._rpc(sock,"gcode/script",{"script":command})
                        except ValueError as exc:
                            with self.lock:
                                self.command_error=str(exc)
                    result=self._rpc(sock,"objects/query",{"objects":{"m300_lll_local":None}})
                state=result["status"]["m300_lll_local"]
                if not state.get("ready"):
                    raise ValueError("LLL auxiliary Klippy is not Ready")
                with self.lock:
                    self.snapshot=state
                    self.updated=time.monotonic()
                    self.io_error=""
                    self.inflight=False
            except (OSError,ValueError,KeyError,TypeError) as exc:
                with self.lock:
                    self.io_error=str(exc)
                    self.link_epoch+=1
                    self.pending=None
                    self.inflight=False
                    self.desired=("OFF",False)
                    if command:
                        self.command_error="Command not confirmed; inspect LLL before retry: "+str(exc)
            self.done.wait(.2)

    def status(self):
        with self.lock:
            state=dict(self.snapshot)
            online=bool(not self.io_error and self.updated and time.monotonic()-self.updated<1.)
            state.update(online=online,link_error=self.io_error,
                         command_error=self.command_error,pending=bool(self.pending or self.inflight),
                         link_epoch=self.link_epoch)
        return state

    def request(self,script,stop=False):
        with self.lock:
            if stop:
                self.pending="LLL_STOP"
                self.desired=("OFF",False)
                return
            if self.pending or self.inflight:
                raise self.printer.command_error("LLL: a command is already pending")
            if self.io_error or not self.updated or time.monotonic()-self.updated>=1.:
                raise self.printer.command_error("LLL: auxiliary connection unavailable")
            self.command_error=""
            self.pending=script
            if script.startswith('LLL_MANUAL '):
                # Prevent a native procedure from racing an in-flight command.
                self.manual_until=time.monotonic()+3.

    def manual_busy(self, state):
        if self.buffer is None:
            return False
        if state['online']:
            return bool(state.get('pending') or (state.get('busy') and state.get('mode') in ('IDLE','INSERT')))
        return time.monotonic()<self.manual_until

    def _owners(self,now):
        stats=self.printer.lookup_object("print_stats",None)
        state=stats.get_status(now).get("state") if stats is not None else "standby"
        sd=self.printer.lookup_object("virtual_sdcard",None)
        active=getattr(sd,"work_timer",None) is not None and state=="printing"
        control=self.printer.lookup_object("m300_print_control",None)
        material=self.printer.lookup_object("m300_filament",None)
        phase=material.machine.state if material is not None and material.is_busy() else ""
        if phase in ("LOADING","PURGING"):
            mode="LOAD"
        elif phase=="UNLOADING":
            mode="UNLOAD"
        elif phase=="WAIT_INSERT":
            mode="INSERT"
        elif phase:
            mode="OFF"
        elif active or (control is not None and control.state in ("PAUSING","RESUMING","STARTING","ENDING")):
            mode="PRINT"
        elif state in ("printing","paused") or (control is not None and (control.busy or control.context is not None)):
            mode="OFF"
        else:
            mode="IDLE"
            for name in ("m300_motion","m300_pad_mesh","m300_calibration","m300_job"):
                owner=self.printer.lookup_object(name,None)
                if owner is not None:
                    busy=getattr(owner,"is_busy",None)
                    flag=getattr(owner,'busy',False)
                    if (callable(busy) and busy() or (flag() if callable(flag) else bool(flag))
                            or getattr(getattr(owner,"machine",None),"active",False)):
                        mode="OFF"
                        break
        return mode,active,control

    def _pause(self,reason):
        now=self.reactor.monotonic()
        if self.pausing or now<self.pause_retry_after:
            return
        self.pausing=True
        self.pause_retry_after=now+2.
        def perform(now):
            try:
                mode,active,control=self._owners(now)
                if active and control is not None and not control.busy and control.context is None:
                    self.gcode.respond_info("LLL/MDM: "+reason)
                    self.gcode.run_script("PAUSE")
            except Exception:
                logging.exception("LLL pause request refused by native owner")
            finally:
                self.pausing=False
        self.reactor.register_callback(perform)

    def _tick(self,now):
        if not self.ready or self.printer.is_shutdown():
            return self.reactor.NEVER
        state=self.status()
        try:
            mode,active,control=self._owners(now)
            self.mode=mode
            buffer,mdm=self.buffer,self.mdm
            if buffer is not None and buffer.enabled:
                if (not state["online"] or state.get("fault") or not state.get("auto_qualified")
                        or state['link_epoch']!=buffer.armed_epoch):
                    buffer.fault=state.get("fault") or "Buffer link/qualification lost"
                    buffer.enabled=False
            if mdm is not None and mdm.enabled:
                if not state["online"] or state['link_epoch']!=mdm.armed_epoch:
                    mdm.fault="MDM link lost"
                    self.mdm_absent_since=None
                elif active and not (control is not None and control.busy):
                    if state.get("mdm_present") is not True:
                        if self.mdm_absent_since is None:self.mdm_absent_since=now
                        if now-self.mdm_absent_since>=.6:mdm.fault="Filament absent at MDM"
                    else:
                        self.mdm_absent_since=None
                        if mdm.motion_qualified:
                            pos=self.extruder.find_past_position(self.main_mcu.estimated_print_time(now))
                            if self.window.observe(True,pos,state["edges"],mdm.detection_length):
                                mdm.fault="No MDM motion during forward extrusion"
                        else:self.window.clear()
                else:
                    self.mdm_absent_since=None
                    self.window.clear()
            else:
                self.mdm_absent_since=None
                self.window.clear()
            fault=next((x.fault for x in (buffer,mdm) if x is not None and x.fault),"")
            if fault and active and control is not None and not control.busy:
                self._pause(fault)
            # No sidecar motor activity with no configured buffer, a fault,
            # or during unrelated services. Disarming never resumes a print.
            desired_mode=mode if buffer is not None and not fault and state["online"] else "OFF"
            with self.lock:
                self.desired=(desired_mode,bool(buffer is not None and buffer.enabled and not fault))
        except Exception as exc:
            logging.exception("LLL primary bridge status error")
            with self.lock:
                self.desired=("OFF",False)
            for option in (self.buffer,self.mdm):
                if option is not None and option.enabled:
                    option.fault=str(exc)
                    option.enabled=False
        return now+.2

    def guard_print(self):
        state=self.status()
        if self.manual_busy(state):
            raise self.printer.command_error('Wait for manual buffer motion to stop')
        for option in (self.buffer,self.mdm):
            if option is not None and option.fault:
                raise self.printer.command_error("LLL/MDM: "+option.fault+"; clear or disable explicitly")
            if option is not None and option.enabled and not state["online"]:
                raise self.printer.command_error("LLL/MDM not connected")
        if self.mdm is not None and self.mdm.enabled and state.get("mdm_present") is not True:
            raise self.printer.command_error("MDM: insert filament before Start/Resume")
        if self.buffer is not None and self.buffer.enabled and state.get("buffer_present") is not True:
            raise self.printer.command_error("LLL: insert filament before Start/Resume")

    def guard_material(self,phase):
        # Unloading is allowed without MDM presence. A disabled optional
        # feature does not alter the OEM/native material wizard.
        state=self.status()
        if self.buffer is not None and (self.buffer.fault or (self.buffer.enabled and not state["online"])):
            raise self.printer.command_error("LLL buffer unavailable during material transport")
        if self.mdm is not None and self.mdm.enabled and phase in ("LOADING","PURGING"):
            if not state["online"] or state.get("mdm_present") is not True:
                raise self.printer.command_error("MDM: filament must reach sensor before confirming load")
        if phase in ("LOADING","UNLOADING","PURGING") and self.manual_busy(state):
            raise self.printer.command_error("Wait for manual buffer motion to stop")

    def get_status(self,now):
        return dict(self.status(),mode=self.mode,buffer_enabled=bool(self.buffer and self.buffer.enabled),
                    mdm_enabled=bool(self.mdm and self.mdm.enabled),
                    buffer_fault=self.buffer.fault if self.buffer else "",
                    mdm_fault=self.mdm.fault if self.mdm else "")

class Option:
    def __init__(self,config,kind):
        self.printer=config.get_printer()
        self.bridge=self.printer.load_object(config,"m300_lll_bridge")
        self.kind=kind
        self.enabled=False  # always explicit arming after restart
        self.armed_epoch=None
        self.fault=""
        self.motion_qualified=False
        self.detection_length=15.
        if kind=="mdm":
            self.motion_qualified=config.getboolean("motion_qualified",False)
            self.detection_length=config.getfloat("detection_length",15.,above=0.,maxval=100.)
        setattr(self.bridge,kind,self)
        gcode=self.printer.lookup_object("gcode")
        prefix="LLL_BUFFER_" if kind=="buffer" else "LLL_MDM_"
        for name,cb in (("STATUS",self.cmd_status),("ENABLE",self.cmd_enable),
                        ("DISABLE",self.cmd_disable),("RESET",self.cmd_reset)):
            gcode.register_command(prefix+name,cb)
        if kind=="buffer":
            for name,cb in (("FEED",self.cmd_feed),("RETRACT",self.cmd_retract),("STOP",self.cmd_disable)):
                gcode.register_command(prefix+name,cb)

    def cmd_enable(self,gcmd):
        state=self.bridge.status()
        if self.fault or not state["online"] or state.get("mask") is None:
            raise gcmd.error("LLL/MDM: connected input snapshot and cleared fault required")
        if self.kind=="buffer" and (not state.get("drive_present") or not state.get("auto_qualified") or state.get("fault")):
            raise gcmd.error("LLL AUTO not qualified; manual tests remain available")
        self.enabled=True
        self.armed_epoch=state['link_epoch']
        self.bridge.window.clear()
        gcmd.respond_info(self.kind+" enabled")

    def cmd_disable(self,gcmd):
        self.enabled=False
        self.fault=""
        self.bridge.window.clear()
        if self.kind=="buffer":
            self.bridge.request("LLL_STOP",stop=True)
        gcmd.respond_info(self.kind+" disabled; no automatic resume")

    def cmd_reset(self,gcmd):
        state=self.bridge.status()
        if not state["online"] or state.get("busy") or state.get("pending"):
            raise gcmd.error("LLL/MDM: stop motion and restore communication first")
        if self.kind=="buffer":
            self.bridge.request("LLL_RESET")
        self.enabled=False
        self.fault=""
        self.bridge.window.clear()
        gcmd.respond_info("Reset requested; re-enable explicitly after checking status")

    def _move(self,gcmd,sign):
        state=self.bridge.status()
        mode,active,_=self.bridge._owners(self.bridge.reactor.monotonic())
        distance=gcmd.get_float("LENGTH",10.,above=0.,maxval=150.)*sign
        limit=150. if state.get("auto_qualified") else 20.
        if (active or self.fault or not state["online"] or state.get("fault") or not state.get('drive_present')
                or state.get("busy") or not manual_allowed(mode,distance,limit)):
            raise gcmd.error("LLL: bounded manual feed only while idle or waiting for insertion")
        self.bridge.request("LLL_MANUAL DISTANCE=%.6f"%distance)
        gcmd.respond_info("LLL manual request queued; verify actual completion in status")

    def cmd_feed(self,gcmd):
        self._move(gcmd,1)

    def cmd_retract(self,gcmd):
        self._move(gcmd,-1)

    def cmd_status(self,gcmd):
        gcmd.respond_info(json.dumps(self.get_status(self.bridge.reactor.monotonic()),sort_keys=True))

    def get_status(self,now):
        return dict(self.bridge.status(),enabled=self.enabled,option_fault=self.fault,
                    motion_qualified=self.motion_qualified,detection_length=self.detection_length)

def load_config(config):
    return LLLBridge(config)

def load_config_prefix(config):
    kind=config.get_name().split()[-1]
    if kind not in ("buffer","mdm"):
        raise config.error("Unknown LLL optional section")
    return Option(config,kind)
