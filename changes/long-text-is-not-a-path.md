Fixed

- **TypeScript strings such as inline SVG no longer break review and pull request reports.** The graph checks for a valid
  path shape before consulting TypeScript output settings, so text no longer becomes a saved filesystem lookup.
