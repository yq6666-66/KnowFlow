/** Offline T18 preflight. Does not upload or modify web/dist. */
import { createHash } from 'node:crypto'
import { execFileSync } from 'node:child_process'
import { lstatSync, readFileSync, readdirSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { pathToFileURL } from 'node:url'

const root = join(import.meta.dirname, '..')
const web = join(root, 'web')
const revision = 'ab472f51ce97b96da8b01582e7a0eae014b76813'
const review = JSON.parse(readFileSync(join(root, 'docs', 'KF-016-Web资源声明.json')))
if (review.revision !== revision) throw new Error('Review revision differs from the source baseline')
// Both commit IDs point to this same immutable source tree. The public
// history uses the repository's GitHub noreply identity.
const sourceTree = '0ae103426649ebbeb67eb67d1be1722db6489ddc'
const meta = 'da6d3703ed11cbe42bd212c725957c98da23cbff1998c05fa4b3d976d1a58e93'
const licenses = {
  react: ['19.3.1', 'LICENSE', meta],
  'react-dom': ['19.3.1', 'LICENSE', meta],
  scheduler: ['0.28.0', 'LICENSE', meta],
  'react-router': ['7.18.8', 'LICENSE.md', '77c9ee6a9c5d5782fb0c50b50d101189116314c14f7df0a1b0d385fc96a7ba49'],
  'lucide-react': ['0.577.0', 'LICENSE', '668dcc52803480e0a026b31140a4cae668772663cd764e5991d252eef03f98db'],
  vite: ['7.3.8', 'LICENSE.md', 'a77a1c089806b39ad339535bdf3677f636c91d96693e8ad7b11fe733f650ea64'],
}
const sha = data => createHash('sha256').update(data).digest('hex')
const git = (...args) => execFileSync('git', args, { cwd: root })

export function sourceFiles() {
  const files = new Map()
  const paths = ['index.html', 'package.json', 'package-lock.json', 'tsconfig.json', 'vite.config.ts', 'src']
  const names = git('ls-tree', '-r', '--name-only', sourceTree, '--', ...paths.map(p => 'web/' + p))
  for (const name of names.toString().trim().split('\n')) {
    files.set(name, git('cat-file', 'blob', sourceTree + ':' + name))
  }
  if (files.size !== 17) throw new Error('Unexpected source baseline')
  return files
}

export function compare(dir, files) {
  const issues = []
  const pending = new Set(files.keys())
  function visit(name) {
    const path = join(dir, name)
    const stat = lstatSync(path)
    if (stat.isSymbolicLink()) issues.push('link ' + name)
    else if (stat.isDirectory() && (!name || [...files.keys()].some(p => p.startsWith(name + '/')))) {
      for (const child of readdirSync(path)) visit(name ? name + '/' + child : child)
    } else if (!stat.isFile() || !files.has(name)) issues.push('excluded ' + name)
    else {
      pending.delete(name)
      if (stat.size !== files.get(name).length || !files.get(name).equals(readFileSync(path))) {
        issues.push('changed ' + name)
      }
    }
  }
  visit('')
  return issues.concat([...pending].map(name => 'missing ' + name))
}

export function notices() {
  const lock = JSON.parse(readFileSync(join(web, 'package-lock.json'))).packages
  return Object.entries(licenses).map(([name, [version, path, digest]]) => {
    const key = 'node_modules/' + name
    const pkg = JSON.parse(readFileSync(join(web, key, 'package.json')))
    const raw = readFileSync(join(web, key, path))
    if (pkg.name !== name || pkg.version !== version || lock[key]?.version !== version || sha(raw) !== digest) {
      throw new Error('Unreviewed package or license: ' + name)
    }
    return [name + '@' + version, 'https://www.npmjs.com/package/' + name + '/v/' + version,
      path + ' SHA-256 ' + digest, raw].join('\n')
  }).join('\n\n')
}

export function authorizedSvgFiles() {
  const { scope, sourceDirectory, sha256 } = review.svgAuthorization
  if (scope !== '仅随 KnowFlow 应用分发' || sourceDirectory !== 'web/public' ||
      Object.keys(sha256).length !== 8) throw new Error('Unexpected SVG authorization')
  const files = new Map()
  for (const [name, digest] of Object.entries(sha256)) {
    if (!/^(logo|mark|section-[0-4]|wave)\.svg$/.test(name)) throw new Error('Unexpected SVG: ' + name)
    const data = git('cat-file', 'blob', sourceTree + ':' + sourceDirectory + '/' + name)
    if (sha(data) !== digest) throw new Error('SVG authorization mismatch: ' + name)
    files.set(name, data)
  }
  const issues = compare(join(root, sourceDirectory), files)
  if (issues.length) throw new Error('Unreviewed public assets: ' + issues.join(', '))
  return files
}

export async function browserFiles() {
  const svg = authorizedSvgFiles()
  const { build } = await import('../web/node_modules/vite/dist/node/index.js')
  const { output } = await build({ root: web, envFile: false, logLevel: 'error', build: { write: false } })
  const files = new Map([['THIRD-PARTY-NOTICES.txt', Buffer.from(notices())]])
  const seen = new Set()
  let count = 0
  for (const item of output) {
    if (!/^(index\.html|assets\/index-[\w-]+\.(js|css))$/.test(item.fileName)) {
      throw new Error('Unreviewed output: ' + item.fileName)
    }
    for (const [id, mod] of Object.entries(item.modules ?? {})) {
      if (!mod.renderedLength) continue
      count++
      if (id === '\0vite/modulepreload-polyfill.js') seen.add('vite')
      else if (id.includes('/node_modules/')) {
        const pkg = id.split('/node_modules/').at(-1).split('/')[0]
        if (!Object.hasOwn(licenses, pkg)) throw new Error('Unreviewed dependency: ' + pkg)
        seen.add(pkg)
      } else if (!id.startsWith(web.replaceAll('\\', '/') + '/src/')) {
        throw new Error('Unreviewed module: ' + id)
      }
    }
    files.set(item.fileName, Buffer.from(item.type === 'chunk' ? item.code : item.source))
  }
  if (seen.size !== Object.keys(licenses).length) throw new Error('Browser dependencies changed')
  if (files.size !== 4 || Object.keys(review.otherBuildFilesSha256).length !== files.size) {
    throw new Error('Unexpected browser output count')
  }
  for (const [name, data] of files) {
    if (sha(data) !== review.otherBuildFilesSha256[name]) throw new Error('Unreviewed build: ' + name)
  }
  console.log(count, 'nonempty modules', [...seen])
  return new Map([...files, ...svg])
}

async function main([action, target, ...extra]) {
  if (!target || extra.length || !['notices', 'source', 'web'].includes(action)) {
    throw new Error('Usage: node scripts/t18_web.mjs notices FILE | source DIR | web DIR')
  }
  if (action === 'notices') return writeFileSync(target, notices(), { flag: 'wx' })
  const files = action === 'source' ? sourceFiles() : await browserFiles()
  const problems = compare(target, files)
  for (const [name, data] of files) console.log(sha(data), name)
  if (problems.length) {
    console.error('BLOCKED', problems)
    process.exitCode = 1
  } else if (action === 'web') {
    console.log('Matches the reviewed KnowFlow web build. SVGs for distribution with KnowFlow only.')
  } else console.log('Matches source review scope only. No release authorization.')
}

if (import.meta.url === pathToFileURL(process.argv[1]).href) await main(process.argv.slice(2))
