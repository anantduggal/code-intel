Fixed

- **Review reports a use of a removed TypeScript field, not only of a method.** When a class, interface or type loses or renames a member and a line still uses it, that line gets an error, also in a file that the change does not touch. Where the type of the object cannot be followed, it stays a warning.
