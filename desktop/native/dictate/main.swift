// aanya_dictate: live on-device dictation with Apple's SpeechAnalyzer (macOS 26+).
//
// stdin : raw PCM, 16 kHz mono signed 16-bit little-endian, as it is captured.
//         Closing stdin means "the person stopped talking": finish and exit.
// stdout: one JSON object per line
//           {"ready":true,"locale":"en-US"}       the recogniser is running
//           {"partial":"text so far"}            whole transcript so far (finalised + in-progress)
//           {"final":"whole transcript"}         once, after stdin closes
//           {"error":"..."}                      could not run; the app falls back
//
// The helper never touches the microphone (the app captures), so it needs no
// privacy permission of its own.
import Foundation
import Speech
import AVFoundation

func emit(_ d: [String: Any]) {
    if let data = try? JSONSerialization.data(withJSONObject: d), let s = String(data: data, encoding: .utf8) {
        print(s); fflush(stdout)
    }
}
func arg(_ name: String) -> String? {
    let a = CommandLine.arguments
    if let i = a.firstIndex(of: name), i + 1 < a.count { return a[i + 1] }
    return nil
}

let inputFormat = AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: 16000, channels: 1, interleaved: true)!

/// Turns stdin's byte chunks into buffers in the recogniser's own format.
final class Feeder {
    let target: AVAudioFormat
    let converter: AVAudioConverter?
    var carry = Data() // an odd trailing byte waits for its other half

    init(target: AVAudioFormat) {
        self.target = target
        let same = target.sampleRate == inputFormat.sampleRate && target.commonFormat == inputFormat.commonFormat
            && target.channelCount == inputFormat.channelCount
        self.converter = same ? nil : AVAudioConverter(from: inputFormat, to: target)
    }

    func buffer(from chunk: Data) -> AVAudioPCMBuffer? {
        carry.append(chunk)
        let frames = carry.count / 2
        if frames == 0 { return nil }
        guard let inBuf = AVAudioPCMBuffer(pcmFormat: inputFormat, frameCapacity: AVAudioFrameCount(frames)) else { return nil }
        inBuf.frameLength = AVAudioFrameCount(frames)
        carry.withUnsafeBytes { raw in
            if let dst = inBuf.int16ChannelData?[0], let src = raw.bindMemory(to: Int16.self).baseAddress {
                dst.update(from: src, count: frames)
            }
        }
        carry.removeFirst(frames * 2)
        guard let converter = converter else { return inBuf }
        let ratio = target.sampleRate / inputFormat.sampleRate
        let capacity = AVAudioFrameCount(Double(frames) * ratio) + 64
        guard let outBuf = AVAudioPCMBuffer(pcmFormat: target, frameCapacity: capacity) else { return nil }
        var supplied = false
        var err: NSError?
        converter.convert(to: outBuf, error: &err) { _, status in
            if supplied { status.pointee = .noDataNow; return nil }
            supplied = true
            status.pointee = .haveData
            return inBuf
        }
        if err != nil || outBuf.frameLength == 0 { return nil }
        return outBuf
    }
}

func pickLocale() async -> Locale {
    let wanted = Locale(identifier: arg("--locale") ?? Locale.current.identifier)
    if let l = await SpeechTranscriber.supportedLocale(equivalentTo: wanted) { return l }
    return Locale(identifier: "en-US")
}

func run() async {
    do {
        let locale = await pickLocale()
        let transcriber = SpeechTranscriber(locale: locale, transcriptionOptions: [],
                                            reportingOptions: [.volatileResults, .fastResults], attributeOptions: [])
        if let req = try await AssetInventory.assetInstallationRequest(supporting: [transcriber]) {
            try await req.downloadAndInstall()
        }
        guard let format = await SpeechAnalyzer.bestAvailableAudioFormat(compatibleWith: [transcriber]) else {
            emit(["error": "no audio format available for the speech model"]); return
        }
        let analyzer = SpeechAnalyzer(modules: [transcriber])
        let (stream, input) = AsyncStream<AnalyzerInput>.makeStream()
        try await analyzer.start(inputSequence: stream)
        emit(["ready": true, "locale": locale.identifier])

        // Finalised phrases accumulate; the phrase still being heard replaces itself.
        let collector = Task { () -> String in
            var done = ""
            var live = ""
            for try await r in transcriber.results {
                let piece = String(r.text.characters)
                if r.isFinal { done += piece; live = "" } else { live = piece }
                emit(["partial": (done + live).trimmingCharacters(in: .whitespacesAndNewlines)])
            }
            return (done + live).trimmingCharacters(in: .whitespacesAndNewlines)
        }

        let feeder = Feeder(target: format)
        let reader = Task.detached {
            let stdin = FileHandle.standardInput
            while true {
                let chunk = stdin.availableData
                if chunk.isEmpty { break } // EOF
                if let buf = feeder.buffer(from: chunk) { input.yield(AnalyzerInput(buffer: buf)) }
            }
            input.finish()
        }
        await reader.value
        try await analyzer.finalizeAndFinishThroughEndOfInput()
        let text = try await collector.value
        emit(["final": text])
    } catch {
        emit(["error": "\(error)"])
    }
}

if #available(macOS 26.0, *) {
    await run()
} else {
    emit(["error": "needs macOS 26 or later"])
}
