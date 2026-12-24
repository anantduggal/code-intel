Fixed

- **A value that Vue or Svelte keeps for a component has its type.** After `const shop = ref(new Shop())` or `let shop = $state(new Shop())`, `shop.value.save()` in the script
  and `@click="shop.save()"` in the markup lead to `Shop.save`. The same goes for `reactive`, `computed`, `defineProps`, `$derived` and the stores of Svelte
  (`$items`). Existing graphs are rebuilt once.
