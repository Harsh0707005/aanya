"""Record, transcribe, analyze, store, and search meetings on this Mac.

Captures mic (ffmpeg) + system audio (Core Audio Process Tap — does NOT
hijack the default output device), transcribes with OpenAI, analyzes with an
LLM, and stores structured records in Postgres.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import wave
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .. import db
from .base import Tool
from .registry import register

try:
    import psycopg
    from psycopg.types.json import Jsonb
except ImportError:  # pragma: no cover
    psycopg = None
    Jsonb = None

try:
    from openai import OpenAI
except ImportError:  # pragma: no cover
    OpenAI = None  # type: ignore[misc, assignment]

# ---------------------------------------------------------------------------
# Paths / constants
# ---------------------------------------------------------------------------

_DEFAULT_HOME = Path.home() / ".aanya" / "meetings"
_ACTIVE_NAME = "active_meeting.json"
_HELPER_NAME = "audio_router"
_SAMPLE_RATE = 48_000
_CHUNK_SECONDS = 15 * 60  # under ~20 min AND under upload size after encode
_MAX_UPLOAD_BYTES = 24 * 1024 * 1024  # stay under OpenAI's 25 MB limit
_TRANSCRIBE_MODEL = "gpt-4o-mini-transcribe"
_ANALYSIS_MODEL = "gpt-4o-mini"
_FFMPEG = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
_FFPROBE = shutil.which("ffprobe") or "/opt/homebrew/bin/ffprobe"
_BREW = shutil.which("brew") or "/opt/homebrew/bin/brew"

_VALID_ACTIONS = frozenset(
    {
        "setup",
        "start",
        "stop",
        "status",
        "list",
        "get",
        "search",
        "delete",
        "process",  # re-run transcription+analysis for a failed/pending meeting
    }
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meetings (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    started_at TIMESTAMPTZ NOT NULL,
    ended_at TIMESTAMPTZ,
    duration_seconds DOUBLE PRECISION,
    summary TEXT,
    topics JSONB NOT NULL DEFAULT '[]'::jsonb,
    decisions JSONB NOT NULL DEFAULT '[]'::jsonb,
    action_items JSONB NOT NULL DEFAULT '[]'::jsonb,
    transcript TEXT,
    segments JSONB NOT NULL DEFAULT '[]'::jsonb,
    participants JSONB NOT NULL DEFAULT '[]'::jsonb,
    notes TEXT,
    status TEXT NOT NULL DEFAULT 'recording',
    error TEXT,
    raw_dir TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS meetings_started_at_idx ON meetings (started_at DESC);
CREATE INDEX IF NOT EXISTS meetings_title_idx ON meetings (lower(title));
"""

# Embedded Swift helper: Process Tap system-audio capture (does NOT change
# the default output device) + get/set/list/destroy helpers. Compiled on
# demand by setup/start whenever the embedded source changes.
_SWIFT_HELPER_SOURCE = r'''
import Foundation
import CoreAudio
import AudioToolbox

func die(_ msg: String) -> Never {
    fputs("error: \(msg)\n", stderr)
    exit(1)
}

func stringProp(_ obj: AudioObjectID, _ sel: AudioObjectPropertySelector,
                scope: AudioObjectPropertyScope = kAudioObjectPropertyScopeGlobal) -> String? {
    var address = AudioObjectPropertyAddress(
        mSelector: sel, mScope: scope, mElement: kAudioObjectPropertyElementMain)
    var dataSize: UInt32 = 0
    guard AudioObjectGetPropertyDataSize(obj, &address, 0, nil, &dataSize) == noErr else { return nil }
    let ptr = UnsafeMutablePointer<CFString?>.allocate(capacity: 1)
    defer { ptr.deallocate() }
    ptr.initialize(to: nil)
    guard AudioObjectGetPropertyData(obj, &address, 0, nil, &dataSize, ptr) == noErr else { return nil }
    return ptr.pointee as String?
}

func allDevices() -> [AudioObjectID] {
    var address = AudioObjectPropertyAddress(
        mSelector: kAudioHardwarePropertyDevices,
        mScope: kAudioObjectPropertyScopeGlobal,
        mElement: kAudioObjectPropertyElementMain)
    var dataSize: UInt32 = 0
    guard AudioObjectGetPropertyDataSize(AudioObjectID(kAudioObjectSystemObject),
                                         &address, 0, nil, &dataSize) == noErr else { return [] }
    let count = Int(dataSize) / MemoryLayout<AudioObjectID>.size
    var ids = [AudioObjectID](repeating: 0, count: count)
    guard AudioObjectGetPropertyData(AudioObjectID(kAudioObjectSystemObject),
                                     &address, 0, nil, &dataSize, &ids) == noErr else { return [] }
    return ids
}

func findDevice(named name: String) -> (AudioObjectID, String)? {
    let needle = name.lowercased()
    for id in allDevices() {
        let n = stringProp(id, kAudioObjectPropertyName) ?? ""
        let uid = stringProp(id, kAudioDevicePropertyDeviceUID) ?? ""
        if n.lowercased() == needle || n.lowercased().contains(needle) || uid.lowercased() == needle {
            return (id, uid)
        }
    }
    return nil
}

func getDefaultOutputUID() -> String {
    var address = AudioObjectPropertyAddress(
        mSelector: kAudioHardwarePropertyDefaultOutputDevice,
        mScope: kAudioObjectPropertyScopeGlobal,
        mElement: kAudioObjectPropertyElementMain)
    var deviceID = AudioObjectID(0)
    var size = UInt32(MemoryLayout<AudioObjectID>.size)
    guard AudioObjectGetPropertyData(AudioObjectID(kAudioObjectSystemObject),
                                     &address, 0, nil, &size, &deviceID) == noErr else {
        die("could not read default output device")
    }
    guard let uid = stringProp(deviceID, kAudioDevicePropertyDeviceUID) else {
        die("default output has no UID")
    }
    return uid
}

func setDefaultOutput(uid: String) {
    guard let (id, _) = findDevice(named: uid) else { die("device not found: \(uid)") }
    var address = AudioObjectPropertyAddress(
        mSelector: kAudioHardwarePropertyDefaultOutputDevice,
        mScope: kAudioObjectPropertyScopeGlobal,
        mElement: kAudioObjectPropertyElementMain)
    var deviceID = id
    let size = UInt32(MemoryLayout<AudioObjectID>.size)
    let status = AudioObjectSetPropertyData(AudioObjectID(kAudioObjectSystemObject),
                                            &address, 0, nil, size, &deviceID)
    if status != noErr { die("set default output failed: \(status)") }
}

// Legacy multi-output (kept for destroy of leftover devices from older builds).
// Speakers MUST be listed first; BlackHole second with drift compensation.
// Even then, macOS often only feeds the first subdevice — do NOT use for capture.
func createMultiOutput(blackHoleUID: String, speakerUID: String, name: String, uid: String) {
    if blackHoleUID == speakerUID {
        die("speaker UID is a BlackHole/virtual device — nothing to pass through")
    }
    let subSpeaker: [String: Any] = [kAudioSubDeviceUIDKey as String: speakerUID]
    let subBlackHole: [String: Any] = [
        kAudioSubDeviceUIDKey as String: blackHoleUID,
        kAudioSubDeviceDriftCompensationKey as String: 1,
    ]
    let desc: [String: Any] = [
        kAudioAggregateDeviceNameKey as String: name,
        kAudioAggregateDeviceUIDKey as String: uid,
        kAudioAggregateDeviceIsPrivateKey as String: false,
        kAudioAggregateDeviceIsStackedKey as String: false,
        kAudioAggregateDeviceMainSubDeviceKey as String: speakerUID,
        kAudioAggregateDeviceClockDeviceKey as String: speakerUID,
        // Physical speakers FIRST — required by macOS for audible pass-through.
        kAudioAggregateDeviceSubDeviceListKey as String: [subSpeaker, subBlackHole],
    ]
    var aggID = AudioObjectID(0)
    let status = AudioHardwareCreateAggregateDevice(desc as CFDictionary, &aggID)
    if status != noErr { die("AudioHardwareCreateAggregateDevice failed: \(status)") }
    print(uid)
}

func destroyDevice(uid: String) {
    guard let (id, _) = findDevice(named: uid) else { return }
    var deviceID = id
    let status = AudioHardwareDestroyAggregateDevice(deviceID)
    if status != noErr { die("destroy aggregate failed: \(status)") }
}

func listAudio() {
    for id in allDevices() {
        let n = stringProp(id, kAudioObjectPropertyName) ?? "?"
        let uid = stringProp(id, kAudioDevicePropertyDeviceUID) ?? "?"
        print("\(n)\t\(uid)")
    }
}

// MARK: - Process Tap system-audio capture (does NOT change default output)

final class CaptureState: @unchecked Sendable {
    var stopRequested = false
    var peak: Float = 0
    var frames: Int = 0
    let au: AudioUnit
    let file: ExtAudioFileRef
    init(au: AudioUnit, file: ExtAudioFileRef) {
        self.au = au
        self.file = file
    }
}

func captureSystem(to path: String) {
    // Global stereo tap of all processes, unmuted so the user keeps hearing
    // their normal speakers. Default output device is never changed.
    let tapDesc = CATapDescription(stereoGlobalTapButExcludeProcesses: [AudioObjectID]())
    tapDesc.name = "Aanya Meeting Tap"
    tapDesc.isPrivate = true
    tapDesc.muteBehavior = CATapMuteBehavior(rawValue: 0)! // unmuted

    var tapID = AudioObjectID()
    var status = AudioHardwareCreateProcessTap(tapDesc, &tapID)
    if status != noErr { die("AudioHardwareCreateProcessTap failed: \(status)") }

    var addr = AudioObjectPropertyAddress(
        mSelector: kAudioTapPropertyUID,
        mScope: kAudioObjectPropertyScopeGlobal,
        mElement: kAudioObjectPropertyElementMain)
    var tapUIDRef: CFString? = nil
    var sz = UInt32(MemoryLayout<CFString?>.size)
    status = AudioObjectGetPropertyData(tapID, &addr, 0, nil, &sz, &tapUIDRef)
    guard status == noErr, let tapUID = tapUIDRef as String? else {
        AudioHardwareDestroyProcessTap(tapID)
        die("could not read tap UID")
    }

    let aggUID = "aanya.meeting.tap.\(UUID().uuidString)"
    let aggDesc: [String: Any] = [
        kAudioAggregateDeviceNameKey as String: "Aanya Meeting Tap Device",
        kAudioAggregateDeviceUIDKey as String: aggUID,
        kAudioAggregateDeviceIsPrivateKey as String: true,
        kAudioAggregateDeviceIsStackedKey as String: false,
        kAudioAggregateDeviceTapListKey as String: [[
            kAudioSubTapUIDKey as String: tapUID,
            kAudioSubTapDriftCompensationKey as String: true,
        ]],
    ]
    var aggID = AudioObjectID(0)
    status = AudioHardwareCreateAggregateDevice(aggDesc as CFDictionary, &aggID)
    if status != noErr {
        AudioHardwareDestroyProcessTap(tapID)
        die("AudioHardwareCreateAggregateDevice (tap) failed: \(status)")
    }

    var acd = AudioComponentDescription(
        componentType: kAudioUnitType_Output,
        componentSubType: kAudioUnitSubType_HALOutput,
        componentManufacturer: kAudioUnitManufacturer_Apple,
        componentFlags: 0, componentFlagsMask: 0)
    guard let comp = AudioComponentFindNext(nil, &acd) else {
        AudioHardwareDestroyAggregateDevice(aggID)
        AudioHardwareDestroyProcessTap(tapID)
        die("HAL output component not found")
    }
    var au: AudioUnit?
    AudioComponentInstanceNew(comp, &au)
    guard let audioUnit = au else {
        AudioHardwareDestroyAggregateDevice(aggID)
        AudioHardwareDestroyProcessTap(tapID)
        die("could not create AudioUnit")
    }

    var enable: UInt32 = 1
    var disable: UInt32 = 0
    AudioUnitSetProperty(audioUnit, kAudioOutputUnitProperty_EnableIO,
                         kAudioUnitScope_Input, 1, &enable,
                         UInt32(MemoryLayout<UInt32>.size))
    AudioUnitSetProperty(audioUnit, kAudioOutputUnitProperty_EnableIO,
                         kAudioUnitScope_Output, 0, &disable,
                         UInt32(MemoryLayout<UInt32>.size))
    var dev = aggID
    AudioUnitSetProperty(audioUnit, kAudioOutputUnitProperty_CurrentDevice,
                         kAudioUnitScope_Global, 0, &dev,
                         UInt32(MemoryLayout<AudioObjectID>.size))

    // Mono 48 kHz int16 — matches the meetings ffmpeg mic capture format.
    var asbd = AudioStreamBasicDescription(
        mSampleRate: 48000,
        mFormatID: kAudioFormatLinearPCM,
        mFormatFlags: kAudioFormatFlagIsSignedInteger | kAudioFormatFlagIsPacked,
        mBytesPerPacket: 2, mFramesPerPacket: 1, mBytesPerFrame: 2,
        mChannelsPerFrame: 1, mBitsPerChannel: 16, mReserved: 0)
    AudioUnitSetProperty(audioUnit, kAudioUnitProperty_StreamFormat,
                         kAudioUnitScope_Output, 1, &asbd,
                         UInt32(MemoryLayout<AudioStreamBasicDescription>.size))

    unlink(path)
    var extFile: ExtAudioFileRef?
    var fileASBD = asbd
    status = ExtAudioFileCreateWithURL(
        URL(fileURLWithPath: path) as CFURL,
        kAudioFileWAVEType,
        &fileASBD,
        nil,
        AudioFileFlags.eraseFile.rawValue,
        &extFile)
    guard status == noErr, let file = extFile else {
        AudioComponentInstanceDispose(audioUnit)
        AudioHardwareDestroyAggregateDevice(aggID)
        AudioHardwareDestroyProcessTap(tapID)
        die("ExtAudioFileCreateWithURL failed: \(status)")
    }

    let state = CaptureState(au: audioUnit, file: file)
    let retained = Unmanaged.passRetained(state)

    var cb = AURenderCallbackStruct(
        inputProc: { (inRefCon, ioActionFlags, inTimeStamp, _, inNumberFrames, _) in
            let st = Unmanaged<CaptureState>.fromOpaque(inRefCon).takeUnretainedValue()
            if st.stopRequested { return noErr }
            var buffer = [Int16](repeating: 0, count: Int(inNumberFrames))
            return buffer.withUnsafeMutableBufferPointer { buf -> OSStatus in
                var abl = AudioBufferList(
                    mNumberBuffers: 1,
                    mBuffers: AudioBuffer(
                        mNumberChannels: 1,
                        mDataByteSize: UInt32(buf.count * MemoryLayout<Int16>.size),
                        mData: UnsafeMutableRawPointer(buf.baseAddress)
                    )
                )
                var flags = ioActionFlags.pointee
                let err = AudioUnitRender(st.au, &flags, inTimeStamp, 1, inNumberFrames, &abl)
                if err != noErr { return err }
                for s in buf {
                    let a = abs(Float(s) / 32768.0)
                    if a > st.peak { st.peak = a }
                }
                st.frames += Int(inNumberFrames)
                return ExtAudioFileWrite(st.file, inNumberFrames, &abl)
            }
        },
        inputProcRefCon: retained.toOpaque()
    )
    AudioUnitSetProperty(audioUnit, kAudioOutputUnitProperty_SetInputCallback,
                         kAudioUnitScope_Global, 0, &cb,
                         UInt32(MemoryLayout<AURenderCallbackStruct>.size))

    status = AudioUnitInitialize(audioUnit)
    if status != noErr {
        ExtAudioFileDispose(file)
        AudioComponentInstanceDispose(audioUnit)
        AudioHardwareDestroyAggregateDevice(aggID)
        AudioHardwareDestroyProcessTap(tapID)
        retained.release()
        die("AudioUnitInitialize failed: \(status)")
    }
    status = AudioOutputUnitStart(audioUnit)
    if status != noErr {
        ExtAudioFileDispose(file)
        AudioComponentInstanceDispose(audioUnit)
        AudioHardwareDestroyAggregateDevice(aggID)
        AudioHardwareDestroyProcessTap(tapID)
        retained.release()
        die("AudioOutputUnitStart failed: \(status)")
    }

    // Signal handlers — cooperative stop so the WAV is finalized cleanly.
    signal(SIGINT) { _ in }
    signal(SIGTERM) { _ in }
    let sigSrc = DispatchSource.makeSignalSource(signal: SIGINT, queue: .main)
    let sigSrc2 = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .main)
    let stop: () -> Void = {
        state.stopRequested = true
        CFRunLoopStop(CFRunLoopGetMain())
    }
    sigSrc.setEventHandler(handler: stop)
    sigSrc2.setEventHandler(handler: stop)
    sigSrc.resume()
    sigSrc2.resume()

    print("ready")
    fflush(stdout)

    // Block until SIGINT/SIGTERM.
    CFRunLoopRun()

    AudioOutputUnitStop(audioUnit)
    ExtAudioFileDispose(file)
    AudioComponentInstanceDispose(audioUnit)
    AudioHardwareDestroyAggregateDevice(aggID)
    AudioHardwareDestroyProcessTap(tapID)
    retained.release()
    fputs("capture-system done frames=\(state.frames) peak=\(state.peak)\n", stderr)
}

let args = CommandLine.arguments
guard args.count >= 2 else {
    die("usage: audio_router <get-default|set-default|create-multi|destroy|list|capture-system> ...")
}

switch args[1] {
case "get-default":
    print(getDefaultOutputUID())
case "set-default":
    guard args.count >= 3 else { die("set-default needs a UID") }
    setDefaultOutput(uid: args[2])
    print("ok")
case "create-multi":
    guard args.count >= 5 else { die("create-multi <blackholeUID> <speakerUID> <name>") }
    let uid = "aanya.meeting.multi.\(UUID().uuidString)"
    createMultiOutput(blackHoleUID: args[2], speakerUID: args[3], name: args[4], uid: uid)
case "destroy":
    guard args.count >= 3 else { die("destroy needs a UID") }
    destroyDevice(uid: args[2])
    print("ok")
case "list":
    listAudio()
case "capture-system":
    guard args.count >= 3 else { die("capture-system needs an output wav path") }
    captureSystem(to: args[2])
default:
    die("unknown command \(args[1])")
}
'''


# ---------------------------------------------------------------------------
# Path helpers (overridable via env for hermetic tests)
# ---------------------------------------------------------------------------


def _meetings_home() -> Path:
    override = os.environ.get("AANYA_MEETINGS_DIR", "").strip()
    return Path(override) if override else _DEFAULT_HOME


def _raw_root() -> Path:
    return _meetings_home() / "raw"


def _transcripts_root() -> Path:
    return _meetings_home() / "transcripts"


def _bin_dir() -> Path:
    return _meetings_home() / "bin"


def _helper_path() -> Path:
    return _bin_dir() / _HELPER_NAME


def _active_path() -> Path:
    return _meetings_home() / _ACTIVE_NAME


def _ensure_dirs() -> None:
    for p in (_meetings_home(), _raw_root(), _transcripts_root(), _bin_dir()):
        p.mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------------------
# Active-meeting state file
# ---------------------------------------------------------------------------


def _read_active() -> dict[str, Any] | None:
    path = _active_path()
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _write_active(state: dict[str, Any]) -> None:
    _ensure_dirs()
    path = _active_path()
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, default=str), encoding="utf-8")
    tmp.replace(path)


def _clear_active() -> None:
    path = _active_path()
    if path.is_file():
        try:
            path.unlink()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Postgres
# ---------------------------------------------------------------------------


def _connect():
    dsn = os.environ.get("DATABASE_URL", "").strip()
    if not dsn or psycopg is None:
        return None
    try:
        conn = db.connect(dsn, connect_timeout=5)
        with conn.cursor() as cur:
            cur.execute(_SCHEMA)
        conn.commit()
        return conn
    except Exception:
        return None


def _db_insert(record: dict[str, Any]) -> str | None:
    conn = _connect()
    if conn is None:
        return "error: could not connect to database (DATABASE_URL / psycopg)"
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO meetings (
                    id, title, started_at, ended_at, duration_seconds,
                    summary, topics, decisions, action_items, transcript,
                    segments, participants, notes, status, error, raw_dir
                ) VALUES (
                    %(id)s, %(title)s, %(started_at)s, %(ended_at)s, %(duration_seconds)s,
                    %(summary)s, %(topics)s, %(decisions)s, %(action_items)s, %(transcript)s,
                    %(segments)s, %(participants)s, %(notes)s, %(status)s, %(error)s, %(raw_dir)s
                )
                ON CONFLICT (id) DO UPDATE SET
                    title = EXCLUDED.title,
                    started_at = EXCLUDED.started_at,
                    ended_at = EXCLUDED.ended_at,
                    duration_seconds = EXCLUDED.duration_seconds,
                    summary = EXCLUDED.summary,
                    topics = EXCLUDED.topics,
                    decisions = EXCLUDED.decisions,
                    action_items = EXCLUDED.action_items,
                    transcript = EXCLUDED.transcript,
                    segments = EXCLUDED.segments,
                    participants = EXCLUDED.participants,
                    notes = EXCLUDED.notes,
                    status = EXCLUDED.status,
                    error = EXCLUDED.error,
                    raw_dir = EXCLUDED.raw_dir
                """,
                {
                    "id": record["id"],
                    "title": record["title"],
                    "started_at": record["started_at"],
                    "ended_at": record.get("ended_at"),
                    "duration_seconds": record.get("duration_seconds"),
                    "summary": record.get("summary"),
                    "topics": Jsonb(record.get("topics") or []),
                    "decisions": Jsonb(record.get("decisions") or []),
                    "action_items": Jsonb(record.get("action_items") or []),
                    "transcript": record.get("transcript"),
                    "segments": Jsonb(record.get("segments") or []),
                    "participants": Jsonb(record.get("participants") or []),
                    "notes": record.get("notes"),
                    "status": record.get("status") or "done",
                    "error": record.get("error"),
                    "raw_dir": record.get("raw_dir"),
                },
            )
        conn.commit()
        return None
    except Exception as exc:
        return f"error: db insert failed: {exc}"
    finally:
        conn.close()


def _db_get(meeting_id: str) -> dict[str, Any] | None | str:
    conn = _connect()
    if conn is None:
        return "error: could not connect to database (DATABASE_URL / psycopg)"
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, title, started_at, ended_at, duration_seconds, summary,
                       topics, decisions, action_items, transcript, segments,
                       participants, notes, status, error, raw_dir, created_at
                FROM meetings WHERE id = %s
                """,
                (meeting_id,),
            )
            row = cur.fetchone()
        if not row:
            return None
        return _row_to_dict(row)
    except Exception as exc:
        return f"error: db get failed: {exc}"
    finally:
        conn.close()


def _db_find_by_title(needle: str) -> list[dict[str, Any]] | str:
    conn = _connect()
    if conn is None:
        return "error: could not connect to database (DATABASE_URL / psycopg)"
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, title, started_at, ended_at, duration_seconds, summary,
                       topics, decisions, action_items, transcript, segments,
                       participants, notes, status, error, raw_dir, created_at
                FROM meetings
                WHERE lower(title) LIKE lower(%s)
                ORDER BY started_at DESC
                LIMIT 20
                """,
                (f"%{needle}%",),
            )
            rows = cur.fetchall()
        return [_row_to_dict(r) for r in rows]
    except Exception as exc:
        return f"error: db title search failed: {exc}"
    finally:
        conn.close()


def _db_list(
    limit: int = 20,
    start_date: str | None = None,
    end_date: str | None = None,
) -> list[dict[str, Any]] | str:
    conn = _connect()
    if conn is None:
        return "error: could not connect to database (DATABASE_URL / psycopg)"
    clauses: list[str] = []
    params: list[Any] = []
    if start_date:
        clauses.append("started_at >= %s::timestamptz")
        params.append(start_date)
    if end_date:
        # Inclusive end-of-day if a bare date was given
        end_val = end_date
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", end_date.strip()):
            end_val = end_date.strip() + " 23:59:59"
        clauses.append("started_at <= %s::timestamptz")
        params.append(end_val)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    params.append(limit)
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT id, title, started_at, ended_at, duration_seconds, summary,
                       topics, decisions, action_items, transcript, segments,
                       participants, notes, status, error, raw_dir, created_at
                FROM meetings
                {where}
                ORDER BY started_at DESC
                LIMIT %s
                """,
                params,
            )
            rows = cur.fetchall()
        return [_row_to_dict(r) for r in rows]
    except Exception as exc:
        return f"error: db list failed: {exc}"
    finally:
        conn.close()


def _db_search(query: str, limit: int = 20) -> list[dict[str, Any]] | str:
    conn = _connect()
    if conn is None:
        return "error: could not connect to database (DATABASE_URL / psycopg)"
    q = f"%{query}%"
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, title, started_at, ended_at, duration_seconds, summary,
                       topics, decisions, action_items, transcript, segments,
                       participants, notes, status, error, raw_dir, created_at
                FROM meetings
                WHERE title ILIKE %s
                   OR summary ILIKE %s
                   OR transcript ILIKE %s
                   OR topics::text ILIKE %s
                   OR decisions::text ILIKE %s
                ORDER BY started_at DESC
                LIMIT %s
                """,
                (q, q, q, q, q, limit),
            )
            rows = cur.fetchall()
        return [_row_to_dict(r) for r in rows]
    except Exception as exc:
        return f"error: db search failed: {exc}"
    finally:
        conn.close()


def _db_delete(meeting_id: str) -> str | None:
    conn = _connect()
    if conn is None:
        return "error: could not connect to database (DATABASE_URL / psycopg)"
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM meetings WHERE id = %s RETURNING id", (meeting_id,))
            row = cur.fetchone()
        conn.commit()
        if not row:
            return f"error: no meeting with id {meeting_id}"
        return None
    except Exception as exc:
        return f"error: db delete failed: {exc}"
    finally:
        conn.close()


def _row_to_dict(row: tuple) -> dict[str, Any]:
    (
        mid, title, started_at, ended_at, duration_seconds, summary,
        topics, decisions, action_items, transcript, segments,
        participants, notes, status, error, raw_dir, created_at,
    ) = row
    return {
        "id": mid,
        "title": title,
        "started_at": _dt_iso(started_at),
        "ended_at": _dt_iso(ended_at),
        "duration_seconds": duration_seconds,
        "summary": summary,
        "topics": topics or [],
        "decisions": decisions or [],
        "action_items": action_items or [],
        "transcript": transcript,
        "segments": segments or [],
        "participants": participants or [],
        "notes": notes,
        "status": status,
        "error": error,
        "raw_dir": raw_dir,
        "created_at": _dt_iso(created_at),
    }


def _dt_iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.isoformat()
    return str(value)


def _summary_preview(summary: str | None, n: int = 160) -> str:
    if not summary:
        return ""
    s = " ".join(summary.split())
    return s if len(s) <= n else s[: n - 1] + "…"


# ---------------------------------------------------------------------------
# Chunk / timestamp helpers (pure — unit-tested)
# ---------------------------------------------------------------------------


def _offset_segments(
    segments: list[dict[str, Any]],
    offset_seconds: float,
) -> list[dict[str, Any]]:
    """Shift segment start/end by offset_seconds (for multi-chunk transcripts)."""
    out: list[dict[str, Any]] = []
    for seg in segments:
        item = dict(seg)
        for key in ("start", "end"):
            if key in item and isinstance(item[key], (int, float)):
                item[key] = float(item[key]) + offset_seconds
        out.append(item)
    return out


def _plan_chunk_windows(
    duration_seconds: float,
    chunk_seconds: float = _CHUNK_SECONDS,
) -> list[tuple[float, float]]:
    """Return (start, end) windows covering [0, duration], each ≤ chunk_seconds."""
    if duration_seconds <= 0:
        return [(0.0, 0.0)]
    windows: list[tuple[float, float]] = []
    t = 0.0
    while t < duration_seconds:
        end = min(t + chunk_seconds, duration_seconds)
        windows.append((t, end))
        t = end
    return windows


def _wav_duration_seconds(path: Path) -> float:
    try:
        with wave.open(str(path), "rb") as wf:
            frames = wf.getnframes()
            rate = wf.getframerate() or 1
            return frames / float(rate)
    except Exception:
        return 0.0


# ---------------------------------------------------------------------------
# Audio routing / ffmpeg helpers
# ---------------------------------------------------------------------------


def _run(
    cmd: list[str],
    *,
    timeout: float = 60,
    check: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run a command non-interactively with a hard timeout.

    stdin is always DEVNULL so nothing can block forever on a password
    prompt or other TTY read. Callers must pass an explicit timeout
    (default 60s) — never omit it for potentially hanging work.
    """
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=check,
        stdin=subprocess.DEVNULL,
    )


def _passwordless_sudo_ok() -> bool:
    """True iff `sudo -n true` succeeds (no interactive password possible).

    Always uses `sudo -n` so this check itself cannot hang waiting for a
    password. Used before any brew cask / pkg install that would internally
    invoke sudo via /usr/sbin/installer.
    """
    try:
        proc = _run(["sudo", "-n", "true"], timeout=10)
        return proc.returncode == 0
    except Exception:
        return False


_BLACKHOLE_MANUAL_INSTALL = "brew install --cask blackhole-2ch"


def _blackhole_needs_admin_error() -> dict[str, Any]:
    """Actionable setup step when BlackHole is missing and sudo isn't passwordless."""
    return {
        "blackhole": "missing_needs_admin",
        "manual_command": _BLACKHOLE_MANUAL_INSTALL,
        "detail": (
            "BlackHole 2ch is not installed. Installing it requires an admin "
            "password (brew cask runs `sudo /usr/sbin/installer`), which cannot "
            "be entered from this non-interactive agent context — attempting "
            "the install would hang forever. Run this yourself in a terminal, "
            f"then re-run setup:\n  {_BLACKHOLE_MANUAL_INSTALL}\n"
            "After install, a reboot (or logout/in) is often required before "
            "BlackHole appears as an audio device."
        ),
    }


def _blackhole_installed() -> bool:
    # Device name after cask install (may need reboot to appear).
    try:
        proc = _run([_FFMPEG, "-f", "avfoundation", "-list_devices", "true", "-i", ""], timeout=15)
        text = (proc.stderr or "") + (proc.stdout or "")
        return "BlackHole" in text
    except Exception:
        return False


def _blackhole_pkg_present() -> bool:
    return Path("/Library/Audio/Plug-Ins/HAL/BlackHole2ch.driver").exists() or Path(
        "/Library/Audio/Plug-Ins/HAL/BlackHole.driver"
    ).exists()


def _compile_helper() -> str | None:
    """Compile the Swift audio_router. Returns error string or None on success."""
    _ensure_dirs()
    helper = _helper_path()
    src = _bin_dir() / "audio_router.swift"
    src.write_text(_SWIFT_HELPER_SOURCE, encoding="utf-8")
    swiftc = shutil.which("swiftc") or "/usr/bin/swiftc"
    try:
        proc = _run(
            [swiftc, "-O",
             "-framework", "CoreAudio",
             "-framework", "AudioToolbox",
             "-framework", "Foundation",
             str(src), "-o", str(helper)],
            timeout=120,
        )
    except Exception as exc:
        return f"error: swiftc failed to run: {exc}"
    if proc.returncode != 0 or not helper.is_file():
        return f"error: swiftc compile failed: {(proc.stderr or proc.stdout or '').strip()}"
    try:
        helper.chmod(helper.stat().st_mode | 0o111)
    except OSError:
        pass
    return None


def _helper_ok() -> bool:
    return _helper_path().is_file() and os.access(_helper_path(), os.X_OK)


def _helper_source_current() -> bool:
    """True when the on-disk helper source matches the embedded Swift source,
    so setup can detect and rebuild a stale compiled binary after an
    embedded-source edit (private aggregate device fix, etc.)."""
    src = _bin_dir() / "audio_router.swift"
    try:
        return src.is_file() and src.read_text(encoding="utf-8") == _SWIFT_HELPER_SOURCE
    except OSError:
        return False


def _helper_cmd(*args: str, timeout: float = 30) -> subprocess.CompletedProcess[str]:
    return _run([str(_helper_path()), *args], timeout=timeout)


def _pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _kill_pid(pid: int | None) -> None:
    if not pid or not _pid_alive(pid):
        return
    try:
        os.kill(pid, signal.SIGINT)
    except OSError:
        pass
    deadline = time.time() + 5
    while time.time() < deadline and _pid_alive(pid):
        time.sleep(0.1)
    if _pid_alive(pid):
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


def _avfoundation_audio_devices() -> list[str]:
    try:
        proc = _run([_FFMPEG, "-f", "avfoundation", "-list_devices", "true", "-i", ""], timeout=15)
        text = (proc.stderr or "") + (proc.stdout or "")
    except Exception:
        return []
    devices: list[str] = []
    in_audio = False
    for line in text.splitlines():
        if "AVFoundation audio devices" in line:
            in_audio = True
            continue
        if "AVFoundation video devices" in line:
            in_audio = False
            continue
        if not in_audio:
            continue
        m = re.search(r"\[\d+\]\s+(.+)$", line)
        if m:
            devices.append(m.group(1).strip())
    return devices


def _pick_mic_name() -> str | None:
    devices = _avfoundation_audio_devices()
    for pref in ("MacBook Air Microphone", "MacBook Pro Microphone", "Built-in Microphone"):
        for d in devices:
            if pref.lower() in d.lower():
                return d
    # First non-BlackHole / non-virtual-ish device
    for d in devices:
        low = d.lower()
        if "blackhole" in low or "multi-output" in low or "aggregate" in low:
            continue
        return d
    return devices[0] if devices else None


def _pick_blackhole_name() -> str | None:
    for d in _avfoundation_audio_devices():
        if "blackhole" in d.lower():
            return d
    return None


def _start_ffmpeg_capture(device_name: str, out_path: Path) -> subprocess.Popen[bytes]:
    # `:N` style is fragile across device-list changes; named devices work with
    # avfoundation when quoted as "none:<name>" (video:audio).
    audio_spec = f"none:{device_name}"
    cmd = [
        _FFMPEG,
        "-y",
        "-f",
        "avfoundation",
        "-i",
        audio_spec,
        "-acodec",
        "pcm_s16le",
        "-ar",
        str(_SAMPLE_RATE),
        "-ac",
        "1",
        str(out_path),
    ]
    from .. import proc_guard

    with proc_guard.service():  # the recording outlives the step that started it
        return subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )


def _start_system_capture(out_path: Path) -> subprocess.Popen[str]:
    """Capture system audio via Process Tap without changing the default output.

    Spawns `audio_router capture-system <path>`, waits for the `ready` handshake,
    then returns the running process (kill with SIGINT to finalize the WAV).
    """
    if not _helper_ok() or not _helper_source_current():
        err = _compile_helper()
        if err:
            raise RuntimeError(err)
    from .. import proc_guard

    with proc_guard.service():  # the recording outlives the step that started it
        proc = subprocess.Popen(
            [str(_helper_path()), "capture-system", str(out_path)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
            text=True,
            bufsize=1,
        )
    # Wait for "ready" (tap + aggregate + AudioUnit started). Cap at 15s.
    deadline = time.time() + 15
    line = ""
    assert proc.stdout is not None
    while time.time() < deadline:
        if proc.poll() is not None:
            err = (proc.stderr.read() if proc.stderr else "") or ""
            raise RuntimeError(
                f"capture-system exited early (code {proc.returncode}): {err.strip()}"
            )
        try:
            import select

            r, _, _ = select.select([proc.stdout], [], [], 0.2)
            if not r:
                continue
            line = proc.stdout.readline().strip()
        except Exception:
            line = proc.stdout.readline().strip()
        if line == "ready":
            return proc
        if line.startswith("error:"):
            raise RuntimeError(line)
    _kill_pid(proc.pid)
    raise RuntimeError("capture-system did not become ready within 15s")


def _cleanup_stale_meeting_devices() -> None:
    """Destroy leftover Aanya multi-output / tap aggregate devices from prior runs."""
    if not _helper_ok():
        return
    try:
        listed = _helper_cmd("list")
    except Exception:
        return
    for line in (listed.stdout or "").splitlines():
        if "\t" not in line:
            continue
        name, uid = line.split("\t", 1)
        low = name.lower()
        if "aanya" in low and ("meeting" in low or "capture" in low or "tap" in low):
            try:
                _helper_cmd("destroy", uid.strip())
            except Exception:
                pass


def _merge_wavs(mic: Path, system: Path, out: Path) -> str | None:
    """Merge mic + system into one stereo WAV (L=mic, R=system)."""
    if not mic.is_file() and not system.is_file():
        return "error: no captured audio files"
    if mic.is_file() and not system.is_file():
        shutil.copy2(mic, out)
        return None
    if system.is_file() and not mic.is_file():
        shutil.copy2(system, out)
        return None
    # Both present: amerge to stereo
    cmd = [
        _FFMPEG, "-y",
        "-i", str(mic),
        "-i", str(system),
        "-filter_complex",
        "[0:a]aformat=sample_rates=48000:channel_layouts=mono[a0];"
        "[1:a]aformat=sample_rates=48000:channel_layouts=mono[a1];"
        "[a0][a1]amerge=inputs=2[a]",
        "-map", "[a]",
        "-ac", "2",
        "-ar", str(_SAMPLE_RATE),
        "-acodec", "pcm_s16le",
        str(out),
    ]
    try:
        proc = _run(cmd, timeout=600)
    except Exception as exc:
        return f"error: merge failed: {exc}"
    if proc.returncode != 0 or not out.is_file():
        return f"error: merge failed: {(proc.stderr or proc.stdout or '').strip()[:500]}"
    return None


def _extract_chunk(src: Path, start: float, end: float, dest: Path) -> str | None:
    """Extract [start,end) to a compact mp3 for upload."""
    duration = max(0.1, end - start)
    cmd = [
        _FFMPEG, "-y",
        "-ss", f"{start:.3f}",
        "-t", f"{duration:.3f}",
        "-i", str(src),
        "-ac", "1",
        "-ar", "16000",
        "-codec:a", "libmp3lame",
        "-b:a", "64k",
        str(dest),
    ]
    try:
        proc = _run(cmd, timeout=300)
    except Exception as exc:
        return f"error: chunk extract failed: {exc}"
    if proc.returncode != 0 or not dest.is_file():
        return f"error: chunk extract failed: {(proc.stderr or '')[:400]}"
    # If somehow still too big, re-encode lower
    if dest.stat().st_size > _MAX_UPLOAD_BYTES:
        smaller = dest.with_suffix(".lo.mp3")
        cmd2 = [
            _FFMPEG, "-y", "-i", str(dest),
            "-ac", "1", "-ar", "16000", "-codec:a", "libmp3lame", "-b:a", "32k",
            str(smaller),
        ]
        proc2 = _run(cmd2, timeout=300)
        if proc2.returncode == 0 and smaller.is_file():
            smaller.replace(dest)
    return None


# ---------------------------------------------------------------------------
# OpenAI transcription + analysis
# ---------------------------------------------------------------------------


def _openai_client() -> Any:
    if OpenAI is None:
        raise RuntimeError("openai package is not installed")
    key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not key:
        raise RuntimeError("OPENAI_API_KEY is not set")
    return OpenAI(api_key=key)


def _transcribe_file(path: Path) -> dict[str, Any]:
    client = _openai_client()
    with path.open("rb") as fh:
        result = client.audio.transcriptions.create(
            model=_TRANSCRIBE_MODEL,
            file=fh,
            response_format="json",
            timestamp_granularities=["segment"],
        )
    # SDK may return object or dict-like
    if hasattr(result, "model_dump"):
        data = result.model_dump()
    elif isinstance(result, dict):
        data = result
    else:
        data = {
            "text": getattr(result, "text", "") or "",
            "segments": [
                s if isinstance(s, dict) else {
                    "start": getattr(s, "start", 0),
                    "end": getattr(s, "end", 0),
                    "text": getattr(s, "text", ""),
                }
                for s in (getattr(result, "segments", None) or [])
            ],
        }
    return data


def _transcribe_merged(
    merged: Path,
    cancel_event: threading.Event | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    duration = _wav_duration_seconds(merged)
    if duration <= 0:
        # ffprobe fallback
        try:
            proc = _run(
                [_FFPROBE, "-v", "error", "-show_entries", "format=duration",
                 "-of", "default=noprint_wrappers=1:nokey=1", str(merged)],
                timeout=30,
            )
            duration = float((proc.stdout or "0").strip() or 0)
        except Exception:
            duration = 0.0

    windows = _plan_chunk_windows(duration if duration > 0 else 1.0)
    # Single short file: skip splitting if under size + duration
    if (
        len(windows) == 1
        and merged.stat().st_size <= _MAX_UPLOAD_BYTES
        and duration <= _CHUNK_SECONDS
    ):
        # Still convert to mp3 if wav is huge / stereo
        if merged.stat().st_size > _MAX_UPLOAD_BYTES or merged.suffix.lower() == ".wav":
            tmp = merged.with_suffix(".upload.mp3")
            err = _extract_chunk(merged, 0.0, max(duration, 0.1), tmp)
            if err:
                # try uploading wav directly
                data = _transcribe_file(merged)
            else:
                data = _transcribe_file(tmp)
                try:
                    tmp.unlink()
                except OSError:
                    pass
        else:
            data = _transcribe_file(merged)
        text = (data.get("text") or "").strip()
        segs = []
        for s in data.get("segments") or []:
            if not isinstance(s, dict):
                continue
            segs.append({
                "start": float(s.get("start") or 0),
                "end": float(s.get("end") or 0),
                "text": (s.get("text") or "").strip(),
            })
        return text, segs

    texts: list[str] = []
    all_segs: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="aanya-meet-chunks-") as td:
        tdir = Path(td)
        for i, (start, end) in enumerate(windows):
            if cancel_event is not None and cancel_event.is_set():
                raise RuntimeError("(cancelled)")
            chunk_path = tdir / f"chunk_{i:03d}.mp3"
            err = _extract_chunk(merged, start, end, chunk_path)
            if err:
                raise RuntimeError(err)
            data = _transcribe_file(chunk_path)
            part = (data.get("text") or "").strip()
            if part:
                texts.append(part)
            raw_segs = []
            for s in data.get("segments") or []:
                if isinstance(s, dict):
                    raw_segs.append({
                        "start": float(s.get("start") or 0),
                        "end": float(s.get("end") or 0),
                        "text": (s.get("text") or "").strip(),
                    })
            all_segs.extend(_offset_segments(raw_segs, start))
    return "\n".join(texts).strip(), all_segs


_ANALYSIS_PROMPT = """You analyze meeting transcripts. Return ONLY valid JSON with this shape:
{
  "title": "string — concise meeting title",
  "participants": ["names if inferable, else empty"],
  "summary": "a few paragraphs summarizing the meeting",
  "key_topics": ["topic", "..."],
  "decisions": ["decision", "..."],
  "action_items": [{"text": "...", "owner": "name or null"}]
}
Do not invent facts that aren't supported by the transcript. If the transcript is empty or near-empty, say so in the summary and leave lists empty.
"""


def _analyze_transcript(
    transcript: str,
    title_hint: str = "",
    participants_hint: list[str] | None = None,
) -> dict[str, Any]:
    client = _openai_client()
    user_parts = []
    if title_hint:
        user_parts.append(f"Working title: {title_hint}")
    if participants_hint:
        user_parts.append("Known participants: " + ", ".join(participants_hint))
    user_parts.append("Transcript:\n" + (transcript or "(empty)"))
    resp = client.chat.completions.create(
        model=_ANALYSIS_MODEL,
        temperature=0.2,
        response_format={"type": "json_object"},
        messages=[
            {"role": "system", "content": _ANALYSIS_PROMPT},
            {"role": "user", "content": "\n\n".join(user_parts)},
        ],
    )
    raw = (resp.choices[0].message.content or "").strip()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        data = {
            "title": title_hint or "Meeting",
            "participants": participants_hint or [],
            "summary": raw[:2000],
            "key_topics": [],
            "decisions": [],
            "action_items": [],
        }
    if participants_hint and not data.get("participants"):
        data["participants"] = list(participants_hint)
    if title_hint and (not data.get("title") or data.get("title") == "Meeting"):
        data["title"] = title_hint
    return data


# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------


def _action_setup() -> str:
    report: dict[str, Any] = {"ok": True, "steps": []}
    _ensure_dirs()
    report["steps"].append({"dirs": "ok", "path": str(_meetings_home())})

    # ffmpeg
    ffmpeg_path = shutil.which("ffmpeg") or (Path(_FFMPEG) if Path(_FFMPEG).is_file() else None)
    if not ffmpeg_path:
        brew = Path(_BREW) if Path(_BREW).is_file() else shutil.which("brew")
        if brew:
            try:
                proc = _run([str(brew), "install", "ffmpeg"], timeout=600)
                report["steps"].append({
                    "ffmpeg_install": "ok" if proc.returncode == 0 else "failed",
                    "detail": (proc.stderr or proc.stdout or "")[-400:],
                })
            except Exception as exc:
                report["steps"].append({"ffmpeg_install": "failed", "detail": str(exc)})
                report["ok"] = False
        else:
            report["steps"].append({"ffmpeg": "missing", "detail": "brew not found"})
            report["ok"] = False
    else:
        report["steps"].append({"ffmpeg": "ok", "path": str(ffmpeg_path)})

    # BlackHole 2ch is OPTIONAL now — system audio is captured via Core Audio
    # Process Tap, which does not require BlackHole or changing the default
    # output. Keep the install/check as a best-effort note for older setups.
    if _blackhole_installed() or _blackhole_pkg_present():
        report["steps"].append({
            "blackhole": "ok" if _blackhole_installed() else "installed_needs_reboot",
            "visible_to_ffmpeg": _blackhole_installed(),
            "pkg_present": _blackhole_pkg_present(),
            "note": "optional — Process Tap is used for system-audio capture",
        })
    else:
        report["steps"].append({
            "blackhole": "skipped_optional",
            "detail": (
                "BlackHole is not required. System audio is captured via "
                "macOS Process Tap without changing the default output device."
            ),
        })

    # DB table
    conn = _connect()
    if conn is None:
        report["steps"].append({
            "database": "unavailable",
            "detail": "DATABASE_URL missing or Postgres unreachable",
        })
        report["ok"] = False
    else:
        conn.close()
        report["steps"].append({"database": "ok", "table": "meetings"})

    # Swift helper (recompile if missing OR the embedded source changed)
    if _helper_ok() and _helper_source_current():
        report["steps"].append({"audio_router": "ok", "path": str(_helper_path())})
    else:
        err = _compile_helper()
        if err:
            report["steps"].append({"audio_router": "failed", "detail": err})
            report["ok"] = False
        else:
            report["steps"].append({"audio_router": "compiled", "path": str(_helper_path())})

    report["ready_to_record"] = bool(
        report["ok"]
        and (shutil.which("ffmpeg") or Path(_FFMPEG).is_file())
        and _helper_ok()
    )
    return json.dumps(report, indent=2)


def _action_start(
    title: str = "",
    participants: list[str] | None = None,
    notes: str = "",
) -> str:
    existing = _read_active()
    if existing and existing.get("status") == "recording":
        # Refuse — one active meeting at a time (do NOT silently stop the old one).
        return (
            "refused: a meeting is already recording "
            f"(id={existing.get('id')}, title={existing.get('title')!r}). "
            "Call action=stop first, then start again."
        )

    # Lightweight setup checks
    _ensure_dirs()
    if not (shutil.which("ffmpeg") or Path(_FFMPEG).is_file()):
        return "error: ffmpeg not found — run action=setup first"
    # Recompile helper whenever the embedded Swift source changed (Process Tap
    # fix, etc.) — start used to only compile when the binary was missing,
    # which left a stale helper in place after source edits.
    if not _helper_ok() or not _helper_source_current():
        err = _compile_helper()
        if err:
            return err

    # Ensure DB table exists (best-effort — recording can proceed; stop needs DB)
    conn = _connect()
    if conn is not None:
        conn.close()

    now = datetime.now().astimezone()
    meeting_id = f"mtg_{now.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
    if not (title or "").strip():
        title = f"Meeting {now.strftime('%Y-%m-%d %H:%M')}"
    parts = list(participants or [])

    # Snapshot the current default output for status/diagnostics only — Process
    # Tap capture does NOT change it (that was the audio-hijack bug).
    previous_uid = ""
    try:
        prev = _helper_cmd("get-default")
        if prev.returncode == 0:
            previous_uid = (prev.stdout or "").strip()
    except Exception:
        pass
    _cleanup_stale_meeting_devices()

    raw_dir = _raw_root() / meeting_id
    raw_dir.mkdir(parents=True, exist_ok=True)
    mic_name = _pick_mic_name()
    if not mic_name:
        return "error: no microphone device found for ffmpeg avfoundation"

    mic_path = raw_dir / "mic.wav"
    system_path = raw_dir / "system.wav"
    sys_proc: subprocess.Popen[str] | None = None
    mic_proc: subprocess.Popen[bytes] | None = None
    try:
        # System audio via Process Tap (leaves speakers as the default output).
        sys_proc = _start_system_capture(system_path)
        mic_proc = _start_ffmpeg_capture(mic_name, mic_path)
    except Exception as exc:
        if sys_proc is not None:
            _kill_pid(sys_proc.pid)
        if mic_proc is not None:
            _kill_pid(mic_proc.pid)
        return f"error: failed to start capture: {exc}"

    time.sleep(0.6)
    if mic_proc.poll() is not None or sys_proc.poll() is not None:
        _kill_pid(mic_proc.pid)
        _kill_pid(sys_proc.pid)
        return (
            "error: capture exited immediately — check mic device / Process Tap "
            f"(mic={mic_name!r})"
        )

    # Confirm we did NOT hijack the default output.
    default_during = previous_uid
    try:
        cur = _helper_cmd("get-default")
        if cur.returncode == 0:
            default_during = (cur.stdout or "").strip()
    except Exception:
        pass

    state = {
        "id": meeting_id,
        "title": title,
        "participants": parts,
        "notes": notes or "",
        "started_at": now.isoformat(),
        "raw_dir": str(raw_dir),
        "mic_path": str(mic_path),
        "system_path": str(system_path),
        "mic_pid": mic_proc.pid,
        "system_pid": sys_proc.pid,
        "previous_output_uid": previous_uid,
        "multi_output_uid": None,  # Process Tap path — no multi-output hijack
        "capture_mode": "process_tap",
        "mic_device": mic_name,
        "system_device": "process_tap",
        "default_output_during": default_during,
        "status": "recording",
    }
    _write_active(state)

    # Placeholder DB row (best-effort)
    _db_insert({
        "id": meeting_id,
        "title": title,
        "started_at": now,
        "ended_at": None,
        "duration_seconds": None,
        "summary": None,
        "topics": [],
        "decisions": [],
        "action_items": [],
        "transcript": None,
        "segments": [],
        "participants": parts,
        "notes": notes or "",
        "status": "recording",
        "error": None,
        "raw_dir": str(raw_dir),
    })

    return json.dumps({
        "status": "recording",
        "id": meeting_id,
        "title": title,
        "participants": parts,
        "started_at": state["started_at"],
        "raw_dir": str(raw_dir),
        "default_output": default_during,
        "message": (
            "Recording mic + system audio via Process Tap. Your normal speaker/"
            "output device stays active (not switched to an Aanya capture device). "
            "Call action=stop when the meeting ends."
        ),
    }, indent=2)


def _restore_audio(previous_uid: str | None, multi_uid: str | None) -> None:
    """Best-effort restore after a legacy multi-output recording.

    Process Tap capture never changes the default output, so this is a no-op
    for new recordings. Kept so stop() still cleans up any leftover aggregate
    from an older build that did hijack the default.
    """
    try:
        if previous_uid:
            _helper_cmd("set-default", previous_uid)
    except Exception:
        pass
    try:
        if multi_uid:
            _helper_cmd("destroy", multi_uid)
    except Exception:
        pass
    _cleanup_stale_meeting_devices()


def _wait_files_flush(paths: list[Path], seconds: float = 2.0) -> None:
    time.sleep(0.3)
    deadline = time.time() + seconds
    last_sizes = {p: -1 for p in paths}
    while time.time() < deadline:
        stable = True
        for p in paths:
            size = p.stat().st_size if p.is_file() else 0
            if size != last_sizes[p]:
                stable = False
                last_sizes[p] = size
        if stable and any(s > 0 for s in last_sizes.values()):
            break
        time.sleep(0.2)


def _process_meeting_files(
    meeting_id: str,
    title: str,
    participants: list[str],
    notes: str,
    started_at: datetime,
    ended_at: datetime,
    raw_dir: Path,
    cancel_event: threading.Event | None = None,
) -> str:
    """Transcribe + analyze + store. Keeps audio on failure; deletes on success."""
    if cancel_event is not None and cancel_event.is_set():
        return "(cancelled)"

    mic = raw_dir / "mic.wav"
    system = raw_dir / "system.wav"
    merged = raw_dir / "merged.wav"
    err = _merge_wavs(mic, system, merged)
    if err:
        _db_insert({
            "id": meeting_id,
            "title": title,
            "started_at": started_at,
            "ended_at": ended_at,
            "duration_seconds": (ended_at - started_at).total_seconds(),
            "summary": None,
            "topics": [],
            "decisions": [],
            "action_items": [],
            "transcript": None,
            "segments": [],
            "participants": participants,
            "notes": notes,
            "status": "failed",
            "error": err,
            "raw_dir": str(raw_dir),
        })
        return err

    try:
        if cancel_event is not None and cancel_event.is_set():
            return "(cancelled)"
        transcript, segments = _transcribe_merged(merged, cancel_event=cancel_event)
        if cancel_event is not None and cancel_event.is_set():
            return "(cancelled)"
        analysis = _analyze_transcript(transcript, title_hint=title, participants_hint=participants)
    except Exception as exc:
        msg = str(exc)
        if msg == "(cancelled)":
            return "(cancelled)"
        _db_insert({
            "id": meeting_id,
            "title": title,
            "started_at": started_at,
            "ended_at": ended_at,
            "duration_seconds": (ended_at - started_at).total_seconds(),
            "summary": None,
            "topics": [],
            "decisions": [],
            "action_items": [],
            "transcript": None,
            "segments": [],
            "participants": participants,
            "notes": notes,
            "status": "failed",
            "error": msg,
            "raw_dir": str(raw_dir),
        })
        return f"error: processing failed: {msg}"

    final_title = (analysis.get("title") or title or "Meeting").strip()
    final_participants = analysis.get("participants") or participants
    record = {
        "id": meeting_id,
        "title": final_title,
        "started_at": started_at,
        "ended_at": ended_at,
        "duration_seconds": round((ended_at - started_at).total_seconds(), 1),
        "summary": analysis.get("summary") or "",
        "topics": analysis.get("key_topics") or analysis.get("topics") or [],
        "decisions": analysis.get("decisions") or [],
        "action_items": analysis.get("action_items") or [],
        "transcript": transcript,
        "segments": segments,
        "participants": final_participants,
        "notes": notes,
        "status": "done",
        "error": None,
        "raw_dir": None,
    }
    db_err = _db_insert(record)
    if db_err:
        # Keep audio so process can retry
        record["status"] = "failed"
        record["error"] = db_err
        record["raw_dir"] = str(raw_dir)
        _db_insert(record)
        return db_err

    # Persist a text copy under transcripts/, then delete raw audio
    try:
        tdir = _transcripts_root()
        tdir.mkdir(parents=True, exist_ok=True)
        (tdir / f"{meeting_id}.json").write_text(
            json.dumps({k: v for k, v in record.items() if k != "started_at"}, default=str, indent=2),
            encoding="utf-8",
        )
    except OSError:
        pass
    try:
        shutil.rmtree(raw_dir, ignore_errors=True)
    except OSError:
        pass

    # Serialize datetimes for return
    out = dict(record)
    out["started_at"] = _dt_iso(started_at)
    out["ended_at"] = _dt_iso(ended_at)
    return json.dumps(out, indent=2, default=str)


def _action_stop(cancel_event: threading.Event | None = None) -> str:
    state = _read_active()
    if not state or state.get("status") != "recording":
        return "error: no meeting is currently recording"

    if cancel_event is not None and cancel_event.is_set():
        return "(cancelled)"

    meeting_id = state["id"]
    title = state.get("title") or "Meeting"
    participants = list(state.get("participants") or [])
    notes = state.get("notes") or ""
    raw_dir = Path(state.get("raw_dir") or (_raw_root() / meeting_id))
    started_at = datetime.fromisoformat(state["started_at"])
    ended_at = datetime.now().astimezone()

    # Stop captures
    _kill_pid(state.get("mic_pid"))
    _kill_pid(state.get("system_pid"))
    _wait_files_flush([
        Path(state.get("mic_path") or raw_dir / "mic.wav"),
        Path(state.get("system_path") or raw_dir / "system.wav"),
    ])

    # Restore audio device BEFORE the long processing step
    _restore_audio(state.get("previous_output_uid"), state.get("multi_output_uid"))
    _clear_active()

    # Mark post-processing in a side file so status can report it
    inflight = _meetings_home() / "processing.json"
    try:
        inflight.write_text(json.dumps({
            "id": meeting_id,
            "title": title,
            "started_at": state["started_at"],
            "phase": "transcribe_analyze",
        }), encoding="utf-8")
    except OSError:
        inflight = None

    try:
        result = _process_meeting_files(
            meeting_id=meeting_id,
            title=title,
            participants=participants,
            notes=notes,
            started_at=started_at,
            ended_at=ended_at,
            raw_dir=raw_dir,
            cancel_event=cancel_event,
        )
    finally:
        if inflight is not None:
            try:
                inflight.unlink()
            except OSError:
                pass
    return result


def _action_status() -> str:
    active = _read_active()
    processing = None
    ppath = _meetings_home() / "processing.json"
    if ppath.is_file():
        try:
            processing = json.loads(ppath.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            processing = {"raw": "unreadable processing.json"}

    if not active:
        return json.dumps({
            "recording": False,
            "processing": processing,
            "message": "No meeting currently recording.",
        }, indent=2)

    started = active.get("started_at")
    try:
        started_dt = datetime.fromisoformat(started) if started else None
    except ValueError:
        started_dt = None
    elapsed = None
    if started_dt is not None:
        elapsed = round((datetime.now().astimezone() - started_dt).total_seconds(), 1)

    mic_pid = active.get("mic_pid")
    sys_pid = active.get("system_pid")
    mic_alive = _pid_alive(mic_pid)
    sys_alive = _pid_alive(sys_pid)
    sizes = {}
    for label, key in (("mic", "mic_path"), ("system", "system_path")):
        p = Path(active.get(key) or "")
        sizes[label] = p.stat().st_size if p.is_file() else 0

    healthy = mic_alive and sys_alive
    return json.dumps({
        "recording": True,
        "healthy": healthy,
        "id": active.get("id"),
        "title": active.get("title"),
        "participants": active.get("participants") or [],
        "started_at": started,
        "elapsed_seconds": elapsed,
        "mic_pid": mic_pid,
        "system_pid": sys_pid,
        "mic_alive": mic_alive,
        "system_alive": sys_alive,
        "file_sizes": sizes,
        "warning": None if healthy else (
            "One or both ffmpeg processes appear dead — call stop and check setup."
        ),
        "processing": processing,
    }, indent=2)


def _action_list(
    limit: int = 20,
    start_date: str = "",
    end_date: str = "",
) -> str:
    try:
        lim = max(1, min(int(limit), 200))
    except (TypeError, ValueError):
        lim = 20
    rows = _db_list(
        limit=lim,
        start_date=(start_date or "").strip() or None,
        end_date=(end_date or "").strip() or None,
    )
    if isinstance(rows, str):
        return rows
    items = []
    for r in rows:
        items.append({
            "id": r["id"],
            "title": r["title"],
            "started_at": r["started_at"],
            "ended_at": r["ended_at"],
            "duration_seconds": r["duration_seconds"],
            "status": r["status"],
            "summary_preview": _summary_preview(r.get("summary")),
            "participants": r.get("participants") or [],
        })
    return json.dumps({"count": len(items), "meetings": items}, indent=2)


def _action_get(meeting_id: str = "", title: str = "") -> str:
    mid = (meeting_id or "").strip()
    title_q = (title or "").strip()
    if mid:
        row = _db_get(mid)
        if isinstance(row, str):
            return row
        if row is None:
            return f"error: no meeting with id {mid}"
        return json.dumps(row, indent=2, default=str)
    if title_q:
        rows = _db_find_by_title(title_q)
        if isinstance(rows, str):
            return rows
        if not rows:
            return f"error: no meeting matching title {title_q!r}"
        # Best fuzzy: prefer exact-ish, else first (newest)
        lower = title_q.lower()
        exact = [r for r in rows if (r.get("title") or "").lower() == lower]
        pick = exact[0] if exact else rows[0]
        return json.dumps(pick, indent=2, default=str)
    return "error: meeting_id or title is required for get"


def _snippet(text: str | None, query: str, radius: int = 80) -> str:
    if not text:
        return ""
    low = text.lower()
    q = query.lower()
    idx = low.find(q)
    if idx < 0:
        return _summary_preview(text, 120)
    start = max(0, idx - radius)
    end = min(len(text), idx + len(query) + radius)
    piece = text[start:end].replace("\n", " ")
    if start > 0:
        piece = "…" + piece
    if end < len(text):
        piece = piece + "…"
    return piece


def _action_search(query: str, limit: int = 20) -> str:
    q = (query or "").strip()
    if not q:
        return "error: query is required for search"
    try:
        lim = max(1, min(int(limit), 100))
    except (TypeError, ValueError):
        lim = 20
    rows = _db_search(q, limit=lim)
    if isinstance(rows, str):
        return rows
    matches = []
    for r in rows:
        snip = _snippet(r.get("transcript"), q) or _snippet(r.get("summary"), q) or r.get("title")
        matches.append({
            "id": r["id"],
            "title": r["title"],
            "started_at": r["started_at"],
            "snippet": snip,
            "summary_preview": _summary_preview(r.get("summary")),
        })
    return json.dumps({"query": q, "count": len(matches), "matches": matches}, indent=2)


def _action_delete(meeting_id: str) -> str:
    mid = (meeting_id or "").strip()
    if not mid:
        return "error: meeting_id is required for delete"
    err = _db_delete(mid)
    if err:
        return err
    # Best-effort: remove leftover raw/transcript files
    raw = _raw_root() / mid
    if raw.is_dir():
        shutil.rmtree(raw, ignore_errors=True)
    tj = _transcripts_root() / f"{mid}.json"
    if tj.is_file():
        try:
            tj.unlink()
        except OSError:
            pass
    return json.dumps({"deleted": mid}, indent=2)


def _action_process(
    meeting_id: str,
    cancel_event: threading.Event | None = None,
) -> str:
    """Re-run transcription+analysis for a meeting that still has raw audio."""
    mid = (meeting_id or "").strip()
    if not mid:
        return "error: meeting_id is required for process"
    row = _db_get(mid)
    if isinstance(row, str):
        return row
    if row is None:
        # Allow processing from raw_dir alone (crashed before DB write finished)
        raw_dir = _raw_root() / mid
        if not raw_dir.is_dir():
            return f"error: no meeting with id {mid}"
        title = f"Meeting {mid}"
        participants: list[str] = []
        notes = ""
        started_at = datetime.now().astimezone()
        ended_at = started_at
    else:
        raw_dir_s = row.get("raw_dir") or ""
        raw_dir = Path(raw_dir_s) if raw_dir_s else _raw_root() / mid
        if not raw_dir.is_dir():
            return (
                f"error: no raw audio left for meeting {mid} "
                "(already processed successfully, or files were removed)"
            )
        title = row.get("title") or f"Meeting {mid}"
        participants = list(row.get("participants") or [])
        notes = row.get("notes") or ""
        try:
            started_at = datetime.fromisoformat(row["started_at"]) if row.get("started_at") else datetime.now().astimezone()
        except ValueError:
            started_at = datetime.now().astimezone()
        try:
            ended_at = datetime.fromisoformat(row["ended_at"]) if row.get("ended_at") else datetime.now().astimezone()
        except ValueError:
            ended_at = datetime.now().astimezone()

    return _process_meeting_files(
        meeting_id=mid,
        title=title,
        participants=participants,
        notes=notes,
        started_at=started_at,
        ended_at=ended_at,
        raw_dir=raw_dir,
        cancel_event=cancel_event,
    )


# ---------------------------------------------------------------------------
# Public handler
# ---------------------------------------------------------------------------


def _meetings(
    action: str,
    title: str = "",
    participants: list[str] | None = None,
    notes: str = "",
    meeting_id: str = "",
    query: str = "",
    limit: int = 20,
    start_date: str = "",
    end_date: str = "",
    cancel_event: threading.Event | None = None,
) -> str:
    """Dispatch meetings actions. Always returns a string; never raises."""
    try:
        act = (action or "").strip().lower()
        if act not in _VALID_ACTIONS:
            return (
                "error: unknown action "
                f"{action!r}; expected one of: {', '.join(sorted(_VALID_ACTIONS))}"
            )
        if act == "setup":
            return _action_setup()
        if act == "start":
            return _action_start(title=title, participants=participants, notes=notes)
        if act == "stop":
            return _action_stop(cancel_event=cancel_event)
        if act == "status":
            return _action_status()
        if act == "list":
            return _action_list(limit=limit, start_date=start_date, end_date=end_date)
        if act == "get":
            return _action_get(meeting_id=meeting_id, title=title)
        if act == "search":
            return _action_search(query=query, limit=limit)
        if act == "delete":
            return _action_delete(meeting_id=meeting_id)
        if act == "process":
            return _action_process(meeting_id=meeting_id, cancel_event=cancel_event)
        return f"error: unhandled action {act}"
    except Exception as exc:  # noqa: BLE001 — tool handlers must not raise
        return f"error: {exc}"


register(
    Tool(
        name="meetings",
        description=(
            "OLDER recorder that runs only when aanya's brain is on this same Mac; prefer the `listen` tool "
            "for hearing meetings and conversations and for questions about them. "
            "Record, transcribe, analyze, store, and search the user's meetings on this Mac. "
            "Records the mic (ffmpeg) AND system audio (macOS Process Tap — does NOT switch "
            "the default output to an Aanya capture device; speakers keep working normally); "
            "after the meeting ends it transcribes via OpenAI's API, runs an LLM analysis "
            "pass, and stores a structured record (summary, key topics, decisions, action "
            "items, full timestamped transcript) in the orchestrator's Postgres DB — the DB "
            "is the source of truth, audio files are temporary. Actions: setup, start, stop, "
            "status, list, get, search, delete, process. Use for anything about recording a "
            "meeting, ending/transcribing one, or recalling what was discussed in a past "
            "meeting."
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": sorted(_VALID_ACTIONS),
                    "description": (
                        "setup: verify/install ffmpeg, dirs, DB table, compile audio helper "
                        "(BlackHole is optional/legacy). start: begin recording (optional "
                        "title/participants/notes) — refuses if already recording; leaves "
                        "the user's normal output device active. stop: end recording, "
                        "transcribe+analyze+store. status: live recording / processing "
                        "state. list: recent meetings (limit, start_date, end_date). get: "
                        "full record by meeting_id or fuzzy title. search: full-text over "
                        "title/summary/transcript (query). delete: remove by meeting_id. "
                        "process: retry transcription+analysis for a failed meeting that "
                        "still has raw audio."
                    ),
                },
                "title": {
                    "type": "string",
                    "description": (
                        "Meeting title for start (optional; auto-generated if omitted). "
                        "Also used as fuzzy title match for get when meeting_id is omitted."
                    ),
                },
                "participants": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional participant names for start (e.g. [\"Ryan\"]).",
                },
                "notes": {
                    "type": "string",
                    "description": "Optional free-form notes stored with the meeting (start).",
                },
                "meeting_id": {
                    "type": "string",
                    "description": "Meeting id for get / delete / process (e.g. mtg_20260813_…).",
                },
                "query": {
                    "type": "string",
                    "description": "Search string for action=search (e.g. 'NPC system').",
                },
                "limit": {
                    "type": "integer",
                    "description": "Max results for list/search (default 20).",
                },
                "start_date": {
                    "type": "string",
                    "description": (
                        "Optional ISO date/datetime lower bound for list "
                        "(e.g. '2026-08-04' for 'last week')."
                    ),
                },
                "end_date": {
                    "type": "string",
                    "description": "Optional ISO date/datetime upper bound for list.",
                },
            },
            "required": ["action"],
        },
        handler=_meetings,
        parallel_safe=False,
    )
)
