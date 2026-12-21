const $ = (selector) => document.querySelector(selector);
const cart = new Map();
let products = [];
let toastTimer;

const icons = {
  "desk-lamp": "✳",
  "travel-mug": "◍",
  notebook: "▤",
  headphones: "◖",
};

function showToast(message) {
  const toast = $("#store-toast");
  toast.textContent = message;
  toast.classList.add("visible");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => toast.classList.remove("visible"), 2800);
}

function money(value) {
  return `$${Number(value).toFixed(2)}`;
}

function renderProducts() {
  const grid = $("#product-grid");
  grid.replaceChildren();
  for (const [index, product] of products.entries()) {
    const card = document.createElement("article");
    card.className = "product-card";
    const art = document.createElement("div");
    art.className = "product-art";
    art.style.backgroundColor = `${product.color}35`;
    const object = document.createElement("div");
    object.className = "product-object";
    object.style.color = product.color;
    object.textContent = icons[product.id] ?? "✳";
    const number = document.createElement("span");
    number.className = "product-number";
    number.textContent = `FIELDWORK OBJECT № 0${index + 1}`;
    const stock = document.createElement("span");
    stock.className = "product-stock";
    stock.textContent = `${product.stock} IN STOCK`;
    art.append(object, number, stock);

    const meta = document.createElement("div");
    meta.className = "product-meta";
    const details = document.createElement("div");
    const name = document.createElement("h3");
    name.textContent = product.name;
    const category = document.createElement("div");
    category.className = "product-category";
    category.textContent = product.category;
    details.append(name, category);
    const price = document.createElement("span");
    price.className = "product-price";
    price.textContent = money(product.price);
    meta.append(details, price);

    const button = document.createElement("button");
    button.className = "add-button";
    button.type = "button";
    button.innerHTML = "<span>Add to bag</span><span>+</span>";
    button.setAttribute("aria-label", `Add ${product.name} to bag`);
    button.addEventListener("click", () => {
      const current = cart.get(product.id) ?? 0;
      if (current >= Math.min(10, product.stock)) {
        showToast(`Only ${product.stock} ${product.name} are in stock.`);
        return;
      }
      cart.set(product.id, current + 1);
      renderCart();
      showToast(`${product.name} added to your bag.`);
    });
    card.append(art, meta, button);
    grid.append(card);
  }
}

function renderCart() {
  const container = $("#cart-items");
  container.replaceChildren();
  const entries = [...cart.entries()];
  const count = entries.reduce((sum, [, quantity]) => sum + quantity, 0);
  $("#cart-count").textContent = count;
  $("#cart-heading-count").textContent = `(${count})`;
  if (!entries.length) {
    const empty = document.createElement("div");
    empty.className = "cart-empty";
    empty.textContent = "Your bag is waiting for something good.";
    container.append(empty);
  }
  let total = 0;
  for (const [productId, quantity] of entries) {
    const product = products.find((candidate) => candidate.id === productId);
    if (!product) continue;
    total += product.price * quantity;
    const line = document.createElement("div");
    line.className = "cart-line";
    const info = document.createElement("div");
    const name = document.createElement("strong");
    name.textContent = product.name;
    const price = document.createElement("small");
    price.textContent = `${money(product.price)} each`;
    info.append(name, price);
    const control = document.createElement("div");
    control.className = "quantity-control";
    const decrease = document.createElement("button");
    decrease.type = "button";
    decrease.textContent = "−";
    decrease.setAttribute("aria-label", `Remove one ${product.name}`);
    decrease.addEventListener("click", () => {
      if (quantity <= 1) cart.delete(productId);
      else cart.set(productId, quantity - 1);
      renderCart();
    });
    const quantityLabel = document.createElement("span");
    quantityLabel.textContent = quantity;
    const increase = document.createElement("button");
    increase.type = "button";
    increase.textContent = "+";
    increase.setAttribute("aria-label", `Add one ${product.name}`);
    increase.disabled = quantity >= Math.min(10, product.stock);
    increase.addEventListener("click", () => {
      cart.set(productId, Math.min(10, quantity + 1));
      renderCart();
    });
    control.append(decrease, quantityLabel, increase);
    line.append(info, control);
    container.append(line);
  }
  $("#cart-total").textContent = money(total);
  $("#order-submit").disabled = entries.length === 0;
}

function renderOrders(orders) {
  const body = $("#orders-list");
  body.replaceChildren();
  if (!orders.length) {
    const row = document.createElement("tr");
    const cell = document.createElement("td");
    cell.className = "table-empty";
    cell.colSpan = 5;
    cell.textContent = "No orders yet. Try placing one above.";
    row.append(cell);
    body.append(row);
    return;
  }
  for (const order of orders) {
    const row = document.createElement("tr");
    const itemNames = order.items.map((item) => `${item.name} × ${item.quantity}`).join(", ");
    const values = [order.id, itemNames, new Date(order.created_at).toLocaleString()];
    for (const value of values) {
      const cell = document.createElement("td");
      cell.textContent = value;
      row.append(cell);
    }
    const status = document.createElement("td");
    const badge = document.createElement("span");
    badge.className = "order-status";
    badge.textContent = order.status;
    status.append(badge);
    row.append(status);
    const total = document.createElement("td");
    total.className = "amount";
    total.textContent = money(order.total);
    row.append(total);
    body.append(row);
  }
}

async function loadOrders() {
  const response = await fetch("/api/orders", { cache: "no-store" });
  if (!response.ok) throw new Error(`Could not load orders (${response.status})`);
  const data = await response.json();
  renderOrders(data.orders);
}

async function startStore() {
  try {
    const response = await fetch("/api/products", { cache: "no-store" });
    if (!response.ok) throw new Error(`Could not load catalog (${response.status})`);
    products = (await response.json()).products;
    renderProducts();
    renderCart();
    await loadOrders();
  } catch (error) {
    $("#catalog-message").hidden = false;
    $("#catalog-message").textContent = error.message;
  }
}

$("#order-submit").addEventListener("click", async () => {
  const button = $("#order-submit");
  button.disabled = true;
  try {
    const response = await fetch("/api/orders", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        items: [...cart.entries()].map(([product_id, quantity]) => ({ product_id, quantity })),
      }),
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error ?? `Order failed (${response.status})`);
    cart.clear();
    renderCart();
    showToast(`Sample order ${data.order.id} placed — no payment was taken.`);
    try {
      const productsResponse = await fetch("/api/products", { cache: "no-store" });
      if (!productsResponse.ok) throw new Error(`Catalog refresh failed (${productsResponse.status})`);
      products = (await productsResponse.json()).products;
      renderProducts();
    } catch (error) {
      showToast(`Order ${data.order.id} was placed, but the catalog did not refresh: ${error.message}`);
    }
    await loadOrders();
  } catch (error) {
    showToast(error.message);
    button.disabled = cart.size === 0;
  }
});

$("#refresh-orders").addEventListener("click", async () => {
  try {
    await loadOrders();
    showToast("Order list refreshed.");
  } catch (error) {
    showToast(error.message);
  }
});

startStore();
