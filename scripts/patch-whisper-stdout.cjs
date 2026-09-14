'use strict'
// Pinned whisper.cpp v1.8.3 opens /dev/stdout instead of using its inherited
// descriptor. Restricted hosts may deny that open without failing inference.
const fs = require('node:fs')
const path = require('node:path')
module.exports = function patchWhisperStdout(source) {
  const file = path.join(source, 'examples/cli/cli.cpp')
  let code = fs.readFileSync(file, 'utf8')
  const original = 'fout = std::ofstream{"/dev/stdout"};'
  const replacement = 'fout.basic_ios<char>::rdbuf(std::cout.rdbuf());\n                    fout.clear();'
  if (code.includes(replacement)) return
  if (code.split(original).length !== 2 || !code.includes('#include <fstream>')) throw new Error('Unexpected Whisper CLI source; review stdout patch before upgrading.')
  code = code.replace('#include <fstream>', '#include <fstream>\n#include <iostream>').replace(original, replacement)
  fs.writeFileSync(file, code)
}
