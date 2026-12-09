#!/usr/bin/env node
/**
 * Change classifier for Watch Skill Core CI.
 *
 * Preserves the `core=` and `workspace=` outputs expected by `.github/workflows/ci.yml`
 * (`workspace` stays `false` in the v2.0 pure AI Video Analysis Engine repository).
 *
 * @module .github/changed-half
 */

import { appendFileSync, readFileSync } from 'node:fs'

export function classifyChanges(paths) {
  const result = { core: false, workspace: false, markdown: false }

  for (const raw of paths) {
    const path = String(raw).trim().replaceAll('\\', '/')
    if (path === '') continue

    if (path.toLowerCase().endsWith('.md')) {
      result.core = true
      result.markdown = true
      continue
    }

    result.core = true
  }

  return result
}

export function outputLines(result) {
  return [`core=${String(result.core)}`, `workspace=${String(result.workspace)}`]
}

function main(argv) {
  let paths
  if (argv.includes('--stdin')) {
    const raw = readAllStdin()
    paths = raw.split(/\0|\r?\n/)
  } else {
    paths = argv.filter(entry => entry !== '--stdin')
  }

  const result = classifyChanges(paths)
  const lines = outputLines(result)
  for (const line of lines) process.stdout.write(`${line}\n`)

  const output = process.env.GITHUB_OUTPUT
  if (typeof output === 'string' && output !== '') {
    appendFileSync(output, `${lines.join('\n')}\n`, 'utf8')
  }
}

function readAllStdin() {
  try {
    return readFileSync(0, 'utf8')
  } catch {
    return ''
  }
}

if (process.argv[1] !== undefined && import.meta.url.endsWith('changed-half.mjs')
  && process.argv[1].endsWith('changed-half.mjs')) {
  main(process.argv.slice(2))
}
