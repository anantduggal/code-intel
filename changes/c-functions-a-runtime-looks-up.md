Fixed

- **`code-intel dead` no longer names the function that starts a Python extension module, nor a native method of a Java class.** Python
  finds `PyInit_fast` by its name in the built module, and Java finds `Java_shop_Cart_total` and `JNI_OnLoad` in the library, so no
  C or C++ code calls them, and they were listed as confirmed dead. Without them the import fails, or the call from Java. A `static` function
  with such a name is still listed: nothing outside its file can find it.
