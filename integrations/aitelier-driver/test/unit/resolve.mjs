// Lets node run the sources as the engine's bundler does: extensionless relative imports
// resolve to .ts, then .tsx.
import { registerHooks } from 'node:module'

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (/^\.{1,2}\//.test(specifier) && !/\.[cm]?[jt]sx?$/.test(specifier)) {
      for (const ext of ['.ts', '.tsx']) {
        try {
          return nextResolve(specifier + ext, context)
        } catch {}
      }
    }
    return nextResolve(specifier, context)
  },
})
