// Checks npm on tar 8 at build time: run by use-tar8, after tar8.patch.
//
//   node check-tar8.js <npm directory> <tar version> <tar8.patch>
//
// Offline: a server on 127.0.0.1 stands in for the hosts npm and node-gyp
// download from. It sends the last 8 bytes of each file (the end of the gzip
// data) half a second after the rest, as a network can: tar 8 stops reading at
// the end of the archive, before them, so only a reader that goes on to the end
// checks a download whole. Exits non-zero, naming each check that failed. npm
// runs from <npm directory>, the one the patch was applied to, not from PATH.
'use strict'

const { spawn } = require('node:child_process')
const crypto = require('node:crypto')
const fs = require('node:fs')
const http = require('node:http')
const os = require('node:os')
const path = require('node:path')
const zlib = require('node:zlib')

const [npmDir, tarVersion, patchFile] = process.argv.slice(2)
if (!npmDir || !tarVersion || !patchFile) {
  console.error('usage: node check-tar8.js <npm directory> <tar version> <tar8.patch>')
  process.exit(2)
}
const tar = require(path.join(npmDir, 'node_modules', 'tar'))
const npmCli = path.join(npmDir, 'bin', 'npm-cli.js')
const gyp = path.join(npmDir, 'node_modules', 'node-gyp', 'bin', 'node-gyp.js')
// tar 7's decompression limit, which npm on tar 8 keeps
const MAX_RATIO = 1000
const work = fs.mkdtempSync(path.join(os.tmpdir(), 'check-tar8-'))
const files = {}
let port = 0
let caches = 0

class CheckFailed extends Error {}
const fail = (message, output = '') => {
  throw new CheckFailed(output ? `${message}\n${output.trim().split('\n').slice(-15).join('\n')}` : message)
}
const sri = data => 'sha512-' + crypto.createHash('sha512').update(data).digest('base64')
const dir = (...parts) => {
  const d = path.join(work, ...parts)
  fs.mkdirSync(d, { recursive: true })
  return d
}
const write = (file, data, mode) => {
  fs.mkdirSync(path.dirname(file), { recursive: true })
  fs.writeFileSync(file, data, { mode })
}

// npm or node with a cache of its own, so that no check reads another's cache.
// node-gyp reads the npm_config_ variables too, and they win over its flags.
const run = (cmd, args, cwd, config = {}) => new Promise((resolve, reject) => {
  const env = {
    ...process.env,
    npm_config_cache: path.join(work, 'cache', String(caches++)),
    npm_config_update_notifier: 'false',
    npm_config_fund: 'false',
    npm_config_audit: 'false',
    npm_config_loglevel: 'error',
    ...config,
  }
  const child = spawn(cmd, args, { cwd, env })
  let output = ''
  child.stdout.on('data', d => (output += d))
  child.stderr.on('data', d => (output += d))
  let timedOut = false
  const timer = setTimeout(() => {
    timedOut = true
    child.kill('SIGKILL')
  }, 120_000)
  child.on('close', code => {
    clearTimeout(timer)
    if (timedOut) {
      reject(new CheckFailed(`${cmd} ${args.join(' ')} did not finish in 2 minutes\n${output.trim().split('\n').slice(-15).join('\n')}`))
    } else {
      resolve({ code, output })
    }
  })
})
const npm = (args, cwd) => run(process.execPath, [npmCli, ...args], cwd)

// a package directory, packed by npm: { tgz, bytes }
const pack = async (name, version, extra = {}) => {
  const src = dir('src', `${name}-${version}`)
  write(path.join(src, 'package.json'), JSON.stringify({ name, version, bin: { [name]: 'bin/cli.js' } }, null, 2) + '\n')
  write(path.join(src, 'bin', 'cli.js'), `#!/usr/bin/env node\nconsole.log('${name} ${version}')\n`, 0o644)
  for (const [file, data] of Object.entries(extra)) {
    write(path.join(src, file), data)
  }
  const { code, output } = await npm(['pack', '--pack-destination', dir('packed')], src)
  if (code !== 0) {
    fail(`npm pack of ${name}@${version} failed`, output)
  }
  const tgz = path.join(work, 'packed', `${name}-${version}.tgz`)
  return { tgz, bytes: fs.readFileSync(tgz) }
}

// a project depending on `spec`, installed by npm: { code, output, lock, app }
const install = async (name, spec, args = []) => {
  const app = dir('apps', `${name}-${caches}`)
  write(path.join(app, 'package.json'), JSON.stringify({ name: 'app', version: '1.0.0', dependencies: { [name]: spec } }))
  const { code, output } = await npm(['install', ...args], app)
  let lock = null
  try {
    lock = JSON.parse(fs.readFileSync(path.join(app, 'package-lock.json'), 'utf8')).packages[`node_modules/${name}`] || null
  } catch {
    // no lockfile: npm wrote none
  }
  return { code, output, lock, app }
}

// a dependency on a URL, with no integrity to check it against
const url = name => `http://127.0.0.1:${port}/${name}.tgz`
const remote = () => ['--allow-remote=all', `--registry=http://127.0.0.1:${port}/`]

const checks = {
  [`npm loads tar ${tarVersion}`]: async () => {
    const loaded = require(path.join(npmDir, 'node_modules', 'tar', 'package.json')).version
    if (loaded !== tarVersion) {
      fail(`npm's tar is ${loaded}`)
    }
    const { code, output } = await npm(['ls', '-g', 'tar'], work)
    const found = output.split(`tar@${tarVersion}`).length - 1
    if (code !== 0 || found !== 4) {
      fail('npm ls -g tar: npm, pacote, libnpmdiff and node-gyp do not all load it', output)
    }
  },

  'each file the patch changes loads': async () => {
    const changed = [...fs.readFileSync(patchFile, 'utf8').matchAll(/^\+\+\+ b\/(\S+\.js)$/gm)].map(m => m[1])
    if (changed.length === 0) {
      fail(`no .js file in ${patchFile}`)
    }
    for (const file of changed) {
      require(path.join(npmDir, file))
    }
  },

  'npm pack, then npm install and npm ci of the tarball, offline': async () => {
    const { tgz } = await pack('check-tar8-pack', '1.0.0')
    const first = await install('check-tar8-pack', `file:${tgz}`, ['--offline'])
    const bin = path.join(first.app, 'node_modules', '.bin', 'check-tar8-pack')
    if (first.code !== 0 || !fs.existsSync(bin)) {
      fail('npm install of the packed tarball failed', first.output)
    }
    fs.rmSync(path.join(first.app, 'node_modules'), { recursive: true })
    const again = await npm(['ci', '--offline'], first.app)
    const ran = await run(bin, [], first.app)
    if (again.code !== 0 || ran.output.trim() !== 'check-tar8-pack 1.0.0') {
      fail('npm ci from the lockfile failed, or the bin it installed does not run', again.output + ran.output)
    }
  },

  'npm diff of two tarballs, offline': async () => {
    const a = await pack('check-tar8-diff', '1.0.0', { 'index.js': 'module.exports = 1\n' })
    const b = await pack('check-tar8-diff', '1.0.1', { 'index.js': 'module.exports = 2\n' })
    const { code, output } = await npm(['diff', '--offline', `--diff=${a.tgz}`, `--diff=${b.tgz}`], work)
    if (code !== 0 || !output.includes('-module.exports = 1') || !output.includes('+module.exports = 2')) {
      fail('npm diff did not show the change', output)
    }
  },

  // tar 8 stops at the end of the archive. Reading the download to its end lets
  // ssri compute its integrity, which npm then writes in the lockfile.
  'a download whose end comes late is recorded with its integrity': async () => {
    const { code, output, lock, app } = await install('check-tar8-late', url('check-tar8-late'), remote())
    const installed = path.join(app, 'node_modules', 'check-tar8-late', 'blob.bin')
    if (code !== 0 || !fs.existsSync(installed)) {
      fail('npm install of an intact download failed', output)
    }
    if (lock?.integrity !== sri(files['check-tar8-late'])) {
      fail(`the lockfile records ${lock?.integrity} for it, not the sha512 of what was served`, output)
    }
    if (!fs.readFileSync(installed).equals(files.blob)) {
      fail('the installed file differs from the packed one')
    }
  },

  // With no integrity to check a download against, the gzip CRC and length
  // are what notice that it is corrupt or cut short, as they did with tar 7.
  'a download with no integrity and a changed byte is refused': async () => {
    await refused('check-tar8-flip', 'Z_DATA_ERROR')
  },
  'a download with no integrity, cut short, is refused': async () => {
    await refused('check-tar8-cut', 'Z_BUF_ERROR')
  },

  // tar 8 limits the decompression ratio only of what it reads, up to the end
  // of the archive: the gzip data after it is limited as tar 7 limited it
  [`a download that decompresses to more than ${MAX_RATIO} times its size is refused`]: async () => {
    await refused('check-tar8-bomb', 'TAR_ABORT')
  },
  'a download with no end is stopped at the same limit': async () => {
    await refused('check-tar8-endless', 'TAR_ABORT')
  },

  // node-gyp's headers download goes on to its end, so the checksum is checked
  'node-gyp checks the headers download whose end comes late': async () => {
    const devdir = dir('gyp-late')
    const { code, output } = await run('node', [gyp, 'install', `--dist-url=http://127.0.0.1:${port}`, `--devdir=${devdir}`], work, {
      npm_config_loglevel: 'verbose',
    })
    if (code !== 0 || !output.includes(`validating download checksum for node-${process.version}-headers.tar.gz`)) {
      fail('node-gyp did not install the headers and check their checksum', output)
    }
  },
  'node-gyp refuses a local headers tarball cut short, or a decompression bomb': async () => {
    const tarballs = { good: files.headers, cut: files.headers.subarray(0, -8), bomb: files.headersBomb }
    const runs = {}
    for (const [name, data] of Object.entries(tarballs)) {
      fs.writeFileSync(path.join(work, `headers-${name}.tgz`), data)
      runs[name] = await run('node', [gyp, 'install', `--tarball=${path.join(work, `headers-${name}.tgz`)}`,
        `--devdir=${dir(`gyp-${name}`)}`], work)
    }
    if (runs.good.code !== 0) {
      fail('node-gyp did not install an intact local headers tarball', runs.good.output)
    }
    if (runs.cut.code === 0 || !runs.cut.output.includes('unexpected end of file')) {
      fail('node-gyp did not refuse a local headers tarball cut short', runs.cut.output)
    }
    if (runs.bomb.code === 0 || !runs.bomb.output.includes(`max decompression ratio exceeded`)) {
      fail('node-gyp did not refuse a local headers tarball that is a decompression bomb', runs.bomb.output)
    }
  },
}

// npm install fails with `errorCode`, and leaves the package neither installed nor locked
const refused = async (name, errorCode) => {
  const { code, output, lock, app } = await install(name, url(name), remote())
  if (code === 0 || fs.existsSync(path.join(app, 'node_modules', name, 'package.json')) || lock?.integrity) {
    fail(`npm installed it (exit ${code}), with the integrity ${lock?.integrity} in the lockfile`, output)
  }
  if (!output.includes(`npm error code ${errorCode}`)) {
    fail(`npm refused it, but not with ${errorCode}`, output)
  }
}

// gzip data of `head`, then of `zeros` zero bytes, and its decompression ratio
const zerosAfter = (head, zeros) => new Promise((resolve, reject) => {
  const gzip = zlib.createGzip({ level: 9 })
  const out = []
  gzip.on('data', d => out.push(d)).on('error', reject).on('end', () => {
    const data = Buffer.concat(out)
    resolve({ data, ratio: (head.length + zeros) / data.length })
  })
  gzip.write(head)
  const block = Buffer.alloc(1 << 20)
  let left = zeros
  const pump = () => {
    while (left > 0) {
      left -= block.length
      if (!gzip.write(block)) {
        gzip.once('drain', pump)
        return
      }
    }
    gzip.end()
  }
  pump()
})

// an archive, then compressed zeros with no end, until the client goes away
const endless = (res, head) => {
  const gzip = zlib.createGzip({ level: 9 })
  const block = Buffer.alloc(1 << 20)
  let open = true
  res.on('close', () => {
    open = false
    gzip.destroy()
  })
  res.writeHead(200, { 'Content-Type': 'application/octet-stream' })
  gzip.pipe(res)
  gzip.write(head)
  const pump = () => {
    while (open) {
      if (!gzip.write(block)) {
        gzip.once('drain', pump)
        return
      }
    }
  }
  pump()
}

const fixtures = async () => {
  // incompressible, so that the gzip data runs on after the end of the archive
  files.blob = crypto.randomBytes(300_000)
  const marker = Buffer.from('check-tar8: the byte the flip check changes')
  const late = await pack('check-tar8-late', '1.0.0', { 'blob.bin': files.blob })
  files['check-tar8-late'] = late.bytes
  // gzip without compression keeps the file content as it is, so that a
  // changed byte changes only the content and the CRC
  const flip = await pack('check-tar8-flip', '1.0.0', { 'blob.bin': files.blob, 'marker.txt': marker })
  const stored = zlib.gzipSync(zlib.gunzipSync(flip.bytes), { level: 0 })
  const at = stored.indexOf(marker)
  if (at < 0) {
    fail('fixture: the marker is not in the uncompressed gzip data')
  }
  stored[at] ^= 1
  files['check-tar8-flip'] = stored
  const cut = await pack('check-tar8-cut', '1.0.0', { 'blob.bin': files.blob })
  files['check-tar8-cut'] = cut.bytes.subarray(0, -8)
  // a package whose gzip data goes on, after the end of the archive, with
  // compressed zeros: 64 MiB of them, or with no end
  const bomb = await pack('check-tar8-bomb', '1.0.0')
  const zeros = await zerosAfter(zlib.gunzipSync(bomb.bytes), 64 << 20)
  if (!(zeros.ratio > MAX_RATIO)) {
    fail(`fixture: the decompression bomb's ratio is ${zeros.ratio}, not more than ${MAX_RATIO}`)
  }
  files['check-tar8-bomb'] = zeros.data
  files.endlessHead = zlib.gunzipSync((await pack('check-tar8-endless', '1.0.0')).bytes)

  // Node.js headers as node-gyp downloads them, with an incompressible header
  const version = process.version
  const src = dir('headers')
  write(path.join(src, `node-${version}`, 'include', 'node', 'node.h'), '#define CHECK_TAR8 1\n')
  write(path.join(src, `node-${version}`, 'include', 'node', 'blob.h'), files.blob)
  write(path.join(src, `node-${version}`, 'include', 'node', 'common.gypi'), '{}\n')
  files.headers = zlib.gzipSync(Buffer.concat([...tar.createSync({ cwd: src }, [`node-${version}`])]))
  // the headers but the incompressible one, then 64 MiB of compressed zeros
  const small = Buffer.concat([...tar.createSync({ cwd: src }, [`node-${version}/include/node/node.h`])])
  const headersBomb = await zerosAfter(small, 64 << 20)
  if (!(headersBomb.ratio > MAX_RATIO)) {
    fail(`fixture: the headers decompression bomb's ratio is ${headersBomb.ratio}, not more than ${MAX_RATIO}`)
  }
  files.headersBomb = headersBomb.data
  files[`${version}/node-${version}-headers.tar.gz`] = files.headers
  const sum = crypto.createHash('sha256').update(files.headers).digest('hex')
  files[`${version}/SHASUMS256.txt`] = Buffer.from(`${sum}  node-${version}-headers.tar.gz\n`)
}

const serve = () => new Promise(resolve => {
  const server = http.createServer((req, res) => {
    const name = decodeURIComponent(req.url.split('?')[0]).replace(/^\/+/, '').replace(/\.tgz$/, '')
    if (name === 'check-tar8-endless') {
      endless(res, files.endlessHead)
      return
    }
    const body = files[name]
    if (!Buffer.isBuffer(body) || (!name.startsWith('check-tar8-') && !name.startsWith('v'))) {
      res.writeHead(404, { 'Content-Length': '2' }).end('{}')
      return
    }
    res.writeHead(200, { 'Content-Type': 'application/octet-stream', 'Content-Length': body.length })
    res.write(body.subarray(0, -8))
    setTimeout(() => res.end(body.subarray(-8)), 500)
  })
  server.listen(0, '127.0.0.1', () => {
    port = server.address().port
    resolve(server)
  })
})

const main = async () => {
  let server
  let failed = 0
  try {
    server = await serve()
    await fixtures()
    for (const [name, check] of Object.entries(checks)) {
      try {
        await check()
        console.log(`check-tar8: ok: ${name}`)
      } catch (er) {
        failed++
        console.error(`check-tar8: FAILED: ${name}: ${er instanceof CheckFailed ? er.message : er.stack}`)
      }
    }
  } finally {
    server?.close()
    fs.rmSync(work, { recursive: true, force: true })
  }
  if (failed) {
    console.error(`check-tar8: ${failed} of ${Object.keys(checks).length} checks failed`)
    process.exit(1)
  }
  console.log(`check-tar8: npm on tar ${tarVersion}: ${Object.keys(checks).length} checks passed`)
}

main().catch(er => {
  console.error(`check-tar8: ${er instanceof CheckFailed ? er.message : er.stack}`)
  process.exit(1)
})
