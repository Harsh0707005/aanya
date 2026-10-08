// apple_stt: transcribe audio with Apple's on-device speech engines.
//
//   one-shot:  apple_stt --engine analyzer|dictation|legacy --file clip.wav [--locale en-US] [--hint "a,b"]
//              prints one JSON line {"text":..., "ms":..., "setup_ms":...} or {"error":...}
//   server:    apple_stt --serve [--locale en-US]
//              reads one JSON request per stdin line ({"id":..,"file":..,"engine":..,"hint":..}),
//              answers one JSON line per request, and keeps the speech assets warm between calls.
import Foundation
import Speech
import AVFoundation

func arg(_ name: String) -> String? {
    let a = CommandLine.arguments
    if let i = a.firstIndex(of: name), i + 1 < a.count { return a[i + 1] }
    return nil
}
func emit(_ d: [String: Any]) {
    if let data = try? JSONSerialization.data(withJSONObject: d), let s = String(data: data, encoding: .utf8) {
        print(s); fflush(stdout)
    }
}
func nowMs() -> Double { Double(DispatchTime.now().uptimeNanoseconds) / 1_000_000 }
func splitHints(_ s: String?) -> [String] {
    (s ?? "").split(separator: ",").map { $0.trimmingCharacters(in: .whitespaces) }.filter { !$0.isEmpty }
}

var assetsReady = Set<String>()

func runModern(file: String, locale: Locale, hints: [String], dictation: Bool) async -> [String: Any] {
    let t0 = nowMs()
    do {
        let audio = try AVAudioFile(forReading: URL(fileURLWithPath: file))
        let module: any SpeechModule
        let results: AsyncThrowingStream<(String, Double, Double), Error>
        if dictation {
            let m = DictationTranscriber(locale: locale, contentHints: [], transcriptionOptions: [], reportingOptions: [], attributeOptions: [])
            module = m
            results = AsyncThrowingStream { c in
                Task { do { for try await r in m.results { c.yield((String(r.text.characters), r.range.start.seconds, r.range.end.seconds)) }; c.finish() } catch { c.finish(throwing: error) } }
            }
        } else {
            let m = SpeechTranscriber(locale: locale, transcriptionOptions: [], reportingOptions: [], attributeOptions: [])
            module = m
            results = AsyncThrowingStream { c in
                Task { do { for try await r in m.results { c.yield((String(r.text.characters), r.range.start.seconds, r.range.end.seconds)) }; c.finish() } catch { c.finish(throwing: error) } }
            }
        }
        let key = "\(dictation)-\(locale.identifier)"
        if !assetsReady.contains(key) {
            if let req = try await AssetInventory.assetInstallationRequest(supporting: [module]) {
                try await req.downloadAndInstall()
            }
            assetsReady.insert(key)
        }
        let analyzer = SpeechAnalyzer(modules: [module])
        if !hints.isEmpty {
            let ctx = AnalysisContext()
            ctx.contextualStrings[.general] = hints
            try await analyzer.setContext(ctx)
        }
        let setup = nowMs() - t0
        let t1 = nowMs()
        // Each result is one finalized phrase with its time range in the audio;
        // `segments` carries them for callers that need timestamps (learn mode).
        let collector = Task { () -> (String, [[String: Any]]) in
            var s = ""
            var segs: [[String: Any]] = []
            for try await (piece, start, end) in results {
                s += piece
                let t = piece.trimmingCharacters(in: .whitespacesAndNewlines)
                if !t.isEmpty {
                    segs.append(["start": start.isFinite ? start : 0, "end": end.isFinite ? end : 0, "text": t])
                }
            }
            return (s, segs)
        }
        if let last = try await analyzer.analyzeSequence(from: audio) {
            try await analyzer.finalizeAndFinish(through: last)
        } else {
            await analyzer.cancelAndFinishNow()
        }
        let (text, segments) = try await collector.value
        return ["text": text.trimmingCharacters(in: .whitespacesAndNewlines), "segments": segments,
                "engine": dictation ? "dictation" : "analyzer", "ms": nowMs() - t1, "setup_ms": setup]
    } catch {
        return ["error": "\(error)"]
    }
}

func runLegacy(file: String, locale: Locale, hints: [String]) -> [String: Any] {
    SFSpeechRecognizer.requestAuthorization { _ in }
    var status = SFSpeechRecognizer.authorizationStatus()
    let deadline = Date().addingTimeInterval(60)
    while status == .notDetermined && Date() < deadline {
        RunLoop.current.run(until: Date().addingTimeInterval(0.2))
        status = SFSpeechRecognizer.authorizationStatus()
    }
    if status != .authorized {
        return ["error": "speech recognition not authorized (status \(status.rawValue)); allow it in System Settings > Privacy & Security > Speech Recognition for your terminal"]
    }
    guard let rec = SFSpeechRecognizer(locale: locale), rec.isAvailable else { return ["error": "recognizer unavailable for \(locale.identifier)"] }
    let req = SFSpeechURLRecognitionRequest(url: URL(fileURLWithPath: file))
    req.requiresOnDeviceRecognition = rec.supportsOnDeviceRecognition
    req.shouldReportPartialResults = false
    if !hints.isEmpty { req.contextualStrings = hints }
    let t1 = nowMs()
    let sem = DispatchSemaphore(value: 0)
    var out = ""; var err: String? = nil
    rec.recognitionTask(with: req) { r, e in
        if let r = r, r.isFinal { out = r.bestTranscription.formattedString; sem.signal() }
        else if let e = e { err = "\(e)"; sem.signal() }
    }
    while sem.wait(timeout: .now()) == .timedOut {
        RunLoop.current.run(until: Date().addingTimeInterval(0.05))
        if nowMs() - t1 > 60000 { return ["error": "timeout"] }
    }
    if let err = err, out.isEmpty { return ["error": err] }
    return ["text": out, "engine": "legacy", "ms": nowMs() - t1, "setup_ms": 0, "on_device": rec.supportsOnDeviceRecognition]
}

func run(engine: String, file: String, locale: Locale, hints: [String]) async -> [String: Any] {
    switch engine {
    case "legacy": return runLegacy(file: file, locale: locale, hints: hints)
    case "analyzer": return await runModern(file: file, locale: locale, hints: hints, dictation: false)
    case "dictation": return await runModern(file: file, locale: locale, hints: hints, dictation: true)
    default: return ["error": "unknown engine \(engine)"]
    }
}

let defaultLocale = Locale(identifier: arg("--locale") ?? "en-US")

if CommandLine.arguments.contains("--serve") {
    emit(["ready": true])
    while let line = readLine() {
        guard let data = line.data(using: .utf8), let req = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
              let file = req["file"] as? String else { emit(["error": "bad request"]); continue }
        let locale = (req["locale"] as? String).map { Locale(identifier: $0) } ?? defaultLocale
        var res = await run(engine: (req["engine"] as? String) ?? "analyzer", file: file, locale: locale, hints: splitHints(req["hint"] as? String))
        if let id = req["id"] { res["id"] = id }
        emit(res)
    }
} else {
    guard let engine = arg("--engine"), let file = arg("--file") else { emit(["error": "usage: --engine analyzer|dictation|legacy --file path | --serve"]); exit(0) }
    emit(await run(engine: engine, file: file, locale: defaultLocale, hints: splitHints(arg("--hint"))))
}
