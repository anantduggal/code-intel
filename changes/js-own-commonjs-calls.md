Fixed

- JavaScript graphs follow calls through a file's own CommonJS exports and add targets proved by calls on another receiver while retaining the export's existing targets for callers outside the project.
  Guards that leave a known constructor in place no longer report an unreachable replacement as a call target.
