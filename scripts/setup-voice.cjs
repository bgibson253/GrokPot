'use strict'
// Reproducible local Whisper setup. No postinstall hook or runtime downloads.
const fs = require('node:fs')
const os = require('node:os')
const path = require('node:path')
const crypto = require('node:crypto')
const { execFileSync } = require('node:child_process')
const { Readable } = require('node:stream')
const { pipeline } = require('node:stream/promises')
const VERSION = '1.8.3'
const SOURCE_SHA = '870ba21409cdf66697dc4db15ebdb13bc67037d76c7cc63756c81471d8f1731a'
const MODEL_SHA = 'bfdff4894dcb76bbf647d56263ea2a96645423f1669176f4844a1bf8e478ad30'
const root = path.resolve(__dirname, '..')
async function download(url, dest, expected) {
  const response = await fetch(url, { signal: AbortSignal.timeout(600000) })
  if (!response.ok || !response.body) throw new Error(`Download failed: ${response.status}`)
  await pipeline(Readable.fromWeb(response.body), fs.createWriteStream(dest, { mode: 0o600 }))
  const hash = crypto.createHash('sha256')
  for await (const chunk of fs.createReadStream(dest)) hash.update(chunk)
  if (hash.digest('hex') !== expected) throw new Error(`Checksum mismatch: ${path.basename(dest)}`)
}
async function main() {
  if (process.platform !== 'darwin') throw new Error('This voice package currently supports macOS only.')
  const cmake = process.env.CMAKE || 'cmake'
  try { execFileSync(cmake, ['--version'], { stdio: 'ignore' }) }
  catch { throw new Error('CMake is required to build local Whisper. Install CMake, or set CMAKE to its executable path.') }
  const work = fs.mkdtempSync(path.join(os.tmpdir(), 'agentdesk-voice-build-'))
  try {
    console.log('Downloading pinned whisper.cpp source and English speech model…')
    await download(`https://github.com/ggml-org/whisper.cpp/archive/refs/tags/v${VERSION}.tar.gz`, path.join(work, 'source.tar.gz'), SOURCE_SHA)
    await download('https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-small.en-q5_1.bin', path.join(work, 'ggml-small.en-q5_1.bin'), MODEL_SHA)
    execFileSync('tar', ['-xzf', path.join(work, 'source.tar.gz'), '-C', work])
    const source = path.join(work, `whisper.cpp-${VERSION}`)
    require('./patch-whisper-stdout.cjs')(source)
    const build = path.join(work, 'build')
    execFileSync(cmake, ['-S', source, '-B', build, '-DCMAKE_BUILD_TYPE=Release', '-DBUILD_SHARED_LIBS=OFF', '-DWHISPER_BUILD_TESTS=OFF', '-DWHISPER_CURL=OFF', '-DGGML_NATIVE=OFF', '-DGGML_METAL_EMBED_LIBRARY=ON', '-DCMAKE_OSX_DEPLOYMENT_TARGET=13.0'], { stdio: 'inherit' })
    execFileSync(cmake, ['--build', build, '--config', 'Release', '--target', 'whisper-cli', '-j', '4'], { stdio: 'inherit' })
    const out = path.join(root, 'native/whisper')
    fs.mkdirSync(out, { recursive: true })
    fs.copyFileSync(path.join(build, 'bin/whisper-cli'), path.join(out, 'whisper-cli'))
    fs.chmodSync(path.join(out, 'whisper-cli'), 0o755)
    fs.copyFileSync(path.join(work, 'ggml-small.en-q5_1.bin'), path.join(out, 'ggml-small.en-q5_1.bin'))
    fs.copyFileSync(path.join(source, 'LICENSE'), path.join(out, 'LICENSE'))
    execFileSync(process.execPath, [path.join(root, 'scripts/build-speech.cjs')], { stdio: 'inherit' })
    console.log('Local voice is ready. Restart GrokPot to use Whisper.')
  } finally { fs.rmSync(work, { recursive: true, force: true }) }
}
main().catch(error => { console.error(error.message); process.exitCode = 1 })
