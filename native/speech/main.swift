import Foundation
import AVFoundation
import CoreAudio

// Speech needs mono samples. Scarlett Solo's mic is input 2, while inputs
// 3/4 are computer loopback, so never fold those into microphone dictation.
func microphoneChannels(deviceName: String, count: Int) -> [Int] {
    if deviceName.lowercased().contains("scarlett solo 4th gen") && count >= 2 { return [1] }
    return Array(0..<min(count, 2))
}
func inputDeviceName() -> String {
    // AVAudioEngine exposes a private aggregate device; query the actual
    // system input that a new engine session follows instead.
    var device = AudioDeviceID(0)
    var size = UInt32(MemoryLayout<AudioDeviceID>.size)
    var defaultInput = AudioObjectPropertyAddress(mSelector: kAudioHardwarePropertyDefaultInputDevice, mScope: kAudioObjectPropertyScopeGlobal, mElement: kAudioObjectPropertyElementMain)
    guard AudioObjectGetPropertyData(AudioObjectID(kAudioObjectSystemObject), &defaultInput, 0, nil, &size, &device) == noErr else { return "" }
    var address = AudioObjectPropertyAddress(mSelector: kAudioObjectPropertyName, mScope: kAudioObjectPropertyScopeGlobal, mElement: kAudioObjectPropertyElementMain)
    var name: CFString = "" as CFString
    size = UInt32(MemoryLayout<CFString>.size)
    let status = withUnsafeMutablePointer(to: &name) { pointer in
        AudioObjectGetPropertyData(device, &address, 0, nil, &size, pointer)
    }
    guard status == noErr else { return "" }
    return name as String
}
func monoMicrophoneBuffer(_ source: AVAudioPCMBuffer, channels: [Int]) -> AVAudioPCMBuffer? {
    guard !channels.isEmpty, channels.allSatisfy({ $0 >= 0 && $0 < Int(source.format.channelCount) }),
          let samples = source.floatChannelData,
          let format = AVAudioFormat(standardFormatWithSampleRate: source.format.sampleRate, channels: 1),
          let mono = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: source.frameLength),
          let output = mono.floatChannelData?[0] else { return nil }
    mono.frameLength = source.frameLength
    for frame in 0..<Int(source.frameLength) {
        var sum: Float = 0
        for channel in channels {
            sum += source.format.isInterleaved ? samples[0][frame * Int(source.format.channelCount) + channel] : samples[channel][frame]
        }
        output[frame] = sum / Float(channels.count)
    }
    return mono
}

// JSON-lines protocol; audio stays in memory and is piped to local Whisper.
func emit(_ value: [String: Any]) {
    if let data = try? JSONSerialization.data(withJSONObject: value) {
        FileHandle.standardOutput.write(data)
        FileHandle.standardOutput.write(Data([10]))
    }
}
// Standard 16 kHz mono PCM WAV, kept in memory for the local recognizer.
func waveData(_ samples: [Int16]) -> Data {
    var data = Data()
    func word<T: FixedWidthInteger>(_ value: T) {
        var little = value.littleEndian
        withUnsafeBytes(of: &little) { data.append(contentsOf: $0) }
    }
    data.append(contentsOf: "RIFF".utf8); word(UInt32(36 + samples.count * 2))
    data.append(contentsOf: "WAVEfmt ".utf8); word(UInt32(16)); word(UInt16(1)); word(UInt16(1))
    word(UInt32(16000)); word(UInt32(32000)); word(UInt16(2)); word(UInt16(16))
    data.append(contentsOf: "data".utf8); word(UInt32(samples.count * 2))
    for sample in samples { word(sample) }
    return data
}
final class Dictation {
    let engine = AVAudioEngine()
    var draining = false
    var ending = false
    var deadline: Timer?
    var inputWatchdog: Timer?
    var lastSnapshot = 0
    var lastLevel = 0
    var hasTap = false
    var samples: [Int16] = []
    var converter: AVAudioConverter?
    let continuous = CommandLine.arguments.contains("--continuous")
    func stopCapture() {
        engine.stop()
        if hasTap { engine.inputNode.removeTap(onBus: 0); hasTap = false }
    }
    func stop() {
        guard !ending && !draining else { return }
        draining = true
        finish()
    }
    func finish(_ error: String? = nil, deliver: Bool = true) {
        guard !ending else { return }
        ending = true
        deadline?.invalidate()
        inputWatchdog?.invalidate()
        stopCapture()
        if let error { emit(["type": "error", "error": error]) }
        else if deliver && !samples.isEmpty {
            emit(["type": "audio", "final": true, "data": waveData(samples).base64EncodedString()])
        } else if deliver {
            emit(["type": "error", "error": "The input device delivered no audio. Check System Settings → Sound → Input."])
        }
        emit(["type": "end"])
        exit(error == nil ? 0 : 1)
    }
    func start() {
        guard CommandLine.arguments.contains("--stream") else {
            finish("Restart GrokPot to activate live Whisper microphone input."); return
        }
        AVCaptureDevice.requestAccess(for: .audio) { allowed in
            DispatchQueue.main.async {
                guard !self.ending else { return }
                guard allowed else {
                    self.finish("Allow Microphone access for GrokPot in System Settings → Privacy & Security."); return
                }
                self.record()
            }
        }
    }
    func record() {
        guard !ending && !draining else { return }
        let input = engine.inputNode
        let format = input.outputFormat(forBus: 0)
        guard format.sampleRate > 0 && format.channelCount > 0 else {
            finish("No microphone is available. Check your sound input device."); return
        }
        let deviceName = inputDeviceName()
        let channels = microphoneChannels(deviceName: deviceName, count: Int(format.channelCount))
        guard format.commonFormat == .pcmFormatFloat32,
              let monoFormat = AVAudioFormat(standardFormatWithSampleRate: format.sampleRate, channels: 1),
              let target = AVAudioFormat(standardFormatWithSampleRate: 16000, channels: 1),
              let converter = AVAudioConverter(from: monoFormat, to: target) else {
            finish("The microphone's audio format is unsupported. Select another sound input."); return
        }
        self.converter = converter
        input.installTap(onBus: 0, bufferSize: 1024, format: format) { buffer, _ in
            if let mono = monoMicrophoneBuffer(buffer, channels: channels) {
                DispatchQueue.main.async { self.consume(mono) }
            }
        }
        hasTap = true
        do {
            engine.prepare()
            try engine.start()
            emit(["type": "ready", "device": deviceName, "channels": channels.map { $0 + 1 }])
            inputWatchdog = Timer.scheduledTimer(withTimeInterval: 3, repeats: false) { _ in
                if self.samples.isEmpty { self.finish("The microphone opened but delivered no audio. Select a working sound input.") }
            }
            deadline = Timer.scheduledTimer(withTimeInterval: 55, repeats: false) { _ in self.stop() }
        } catch { finish("Could not open the microphone. Check your sound input device.") }
    }
    func consume(_ mono: AVAudioPCMBuffer) {
        guard !ending && !draining, mono.frameLength > 0,
              let input = mono.floatChannelData?[0], let converter else { return }
        let count = AVAudioFrameCount(ceil(Double(mono.frameLength) * 16000 / mono.format.sampleRate)) + 32
        guard let output = AVAudioPCMBuffer(pcmFormat: converter.outputFormat, frameCapacity: count) else { return }
        var supplied = false
        var error: NSError?
        let status = converter.convert(to: output, error: &error) { _, state in
            if supplied { state.pointee = .noDataNow; return nil }
            supplied = true; state.pointee = .haveData; return mono
        }
        guard status != .error, error == nil, let converted = output.floatChannelData?[0] else {
            finish("Could not convert microphone audio."); return
        }
        for index in 0..<Int(output.frameLength) {
            let sample = converted[index].isFinite ? max(-1, min(1, converted[index])) : 0
            samples.append(Int16(sample * 32767))
        }
        var energy: Float = 0
        for frame in 0..<Int(mono.frameLength) { energy += input[frame] * input[frame] }
        if samples.count - lastLevel >= 3200 {
            lastLevel = samples.count
            emit(["type": "level", "rms": sqrt(energy / Float(mono.frameLength))])
        }
        // No amplitude gate: Whisper receives every second from the first
        // sample, including the start of the request and background noise.
        // The host decides when words have ended using Whisper timestamps.
        if samples.count >= 16000 * 55 { stop(); return }
        if samples.count - lastSnapshot >= 16000 {
            lastSnapshot = samples.count
            emit(["type": "audio", "final": false, "data": waveData(samples).base64EncodedString()])
        }
    }
}
let dictation = Dictation()
// Parent closes stdin on cancellation, reload, or exit: never leave the mic running.
DispatchQueue.global().async {
    while let line = readLine() {
        if line == "stop" { DispatchQueue.main.async { dictation.stop() }; return }
        DispatchQueue.main.async { dictation.finish(deliver: false) }
    }
    DispatchQueue.main.async { dictation.finish(deliver: false) }
}
dictation.start()
RunLoop.main.run()
