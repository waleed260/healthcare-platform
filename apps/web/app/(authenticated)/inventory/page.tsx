"use client";

import { FormEvent, useCallback, useEffect, useMemo, useState } from "react";
import { api, apiPage, errorMessage, label, money, post, writeHeaders } from "../_lib/client";
import { useToast } from "../_lib/toast";
import { useConfirm } from "../_lib/confirm";
import Drawer from "../_lib/drawer";

// Derive a backend-valid slug (^[a-z0-9][a-z0-9-]*$) from a free-text category name so staff
// never have to hand-craft one — the strict pattern was the silent "Add category" failure.
const slugify = (value: string) => value.toLowerCase().trim().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "");

// Short mark for the row badge: alphanumerics only, capped, so long SKUs and order numbers
// can never spill out of the fixed-width tile.
const mark = (value: string | null | undefined, length = 3) =>
  (value ?? "").replace(/[^A-Za-z0-9]/g, "").slice(0, length).toUpperCase() || "—";

const initials = (value: string) =>
  value.split(/\s+/).filter(Boolean).slice(0, 2).map((word) => word[0]).join("").toUpperCase() || "—";

/* ── types ──────────────────────────────────────────────────────────── */

type Product = { id: string; name: string; sku: string | null; product_type: string | null; unit: string; minimum_stock: string; status: string; version: number; category_id: string | null; cost_minor: number | null; selling_price_minor: number | null; currency: string | null; tax_inclusive: boolean };
type Stock = { id: string; branch_id: string; branch_name: string; product_id: string; product_name: string; product_type: string | null; unit: string; minimum_stock: string; category_id: string | null; quantity: string; low_stock: boolean; version: number; warehouse_id: string | null; warehouse_name: string | null };
type Branch = { id: string; name: string };
type Category = { id: string; name: string; slug: string; display_order: number };
type Session = { permissions?: string[]; user?: { id: string; display_name: string } };

type Supplier = { id: string; name: string; contact_name: string | null; email: string | null; phone: string | null; address: Record<string, string> | null; notes: string | null; status: string; version: number; created_at: string };
type Warehouse = { id: string; name: string; code: string; branch_id: string; branch_name: string; warehouse_type: string; contact_name: string | null; contact_phone: string | null; address: Record<string, string> | null; status: string; version: number; created_at: string };
type PurchaseOrder = { id: string; order_number: string; supplier_id: string; supplier_name: string; warehouse_id: string; warehouse_name: string; status: string; total_minor: number; currency: string; line_count: number; version: number; created_at: string };
type PurchaseOrderDetail = PurchaseOrder & { notes: string | null; ordered_by_name: string | null; ordered_at: string | null; received_at: string | null; lines: POLine[] };
type POLine = { id: string; product_id: string; product_name: string; quantity_ordered: string; quantity_received: string; unit_cost_minor: number };

type Transfer = { id: string; transfer_number: string; status: string; source_warehouse_id: string; source_warehouse_name: string; destination_warehouse_id: string; destination_warehouse_name: string; initiated_by_name: string; driver_name: string | null; line_count: number; version: number; created_at: string };
type TransferDetail = {
  id: string; transfer_number: string; status: string; notes: string | null; version: number; created_at: string; updated_at: string;
  source_warehouse_name: string; source_warehouse_code: string; source_branch_name: string;
  dest_warehouse_name: string; dest_warehouse_code: string; dest_branch_name: string;
  initiated_by_name: string; driver_name: string | null; driver_phone: string | null;
  handed_over_by_name: string | null; handed_over_at: string | null;
  received_by_name: string | null; received_at: string | null;
  cancelled_by_name: string | null; cancelled_at: string | null; cancel_reason: string | null;
  lines: TransferLine[];
};
type TransferLine = { id: string; product_id: string; product_name: string; sku: string | null; unit: string; quantity_sent: string; quantity_received: string | null; condition: string | null; checked_by_name: string | null; checked_at: string | null; notes: string | null };

const TABS = ["Stock", "Products", "Suppliers", "Purchases", "Warehouses", "Transfers"] as const;
type Tab = typeof TABS[number];

const UNIT_OPTIONS = ["Pieces", "mg", "ml", "g", "kg", "L", "Box", "Pack", "Tablet", "Capsule", "Vial", "Ampoule", "Tube"] as const;

const STATUS_MAP: Record<string, string> = { active: "paid", archived: "void", draft: "pending", ordered: "scheduled", partially_received: "pending", received: "paid", cancelled: "void", created: "pending", handover_for_transit: "scheduled" };

function StatusBadge({ status }: { status: string }) {
  return <span className={`pipeline-status status-${STATUS_MAP[status] ?? "pending"}`}>{label(status)}</span>;
}

function fmtDate(iso: string | null) {
  if (!iso) return "—";
  return new Date(iso).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
}

function PanelHeading({ eyebrow, title, note, count }: { eyebrow: string; title: string; note?: string; count?: string }) {
  return <div className="surface-card-heading">
    <div>
      <p className="eyebrow">{eyebrow}</p>
      <h2>{title}</h2>
      {note && <p>{note}</p>}
    </div>
    {count && <span className="inv-count">{count}</span>}
  </div>;
}

function Empty({ title, note }: { title: string; note: string }) {
  return <div className="inv-empty"><strong>{title}</strong><span>{note}</span></div>;
}

/* ── page ───────────────────────────────────────────────────────────── */

export default function InventoryPage() {
  const [tab, setTab] = useState<Tab>("Stock");
  const [permissions, setPermissions] = useState<string[]>([]);
  const [session, setSession] = useState<Session | null>(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  // shared
  const [products, setProducts] = useState<Product[]>([]);
  const [stock, setStock] = useState<Stock[]>([]);
  const [branches, setBranches] = useState<Branch[]>([]);
  const [categories, setCategories] = useState<Category[]>([]);

  // suppliers
  const [suppliers, setSuppliers] = useState<Supplier[]>([]);
  const [showSupplierForm, setShowSupplierForm] = useState(false);
  const [supplierSearch, setSupplierSearch] = useState("");
  const [supplierStatus, setSupplierStatus] = useState("all");
  const [sName, setSName] = useState(""); const [sContact, setSContact] = useState(""); const [sEmail, setSEmail] = useState(""); const [sPhone, setSPhone] = useState(""); const [sNotes, setSNotes] = useState("");

  // warehouses
  const [warehouses, setWarehouses] = useState<Warehouse[]>([]);
  const [showWarehouseForm, setShowWarehouseForm] = useState(false);
  const [warehouseSearch, setWarehouseSearch] = useState("");
  const [warehouseStatus, setWarehouseStatus] = useState("all");
  const [wName, setWName] = useState(""); const [wCode, setWCode] = useState(""); const [wBranch, setWBranch] = useState(""); const [wType, setWType] = useState("warehouse"); const [wContactName, setWContactName] = useState(""); const [wContactPhone, setWContactPhone] = useState("");

  // purchases
  const [purchases, setPurchases] = useState<PurchaseOrder[]>([]);
  const [showPOForm, setShowPOForm] = useState(false);
  const [purchaseSearch, setPurchaseSearch] = useState("");
  const [purchaseStatus, setPurchaseStatus] = useState("all");
  const [poSupplier, setPOSupplier] = useState(""); const [poWarehouse, setPOWarehouse] = useState(""); const [poNotes, setPONotes] = useState("");
  const [poLines, setPOLines] = useState<{ product_id: string; quantity_ordered: string; unit_cost_minor: string }[]>([{ product_id: "", quantity_ordered: "1", unit_cost_minor: "0" }]);
  const [poDetail, setPODetail] = useState<PurchaseOrderDetail | null>(null); const [showPODrawer, setShowPODrawer] = useState(false);
  const [poReceiveLines, setPOReceiveLines] = useState<{ line_id: string; quantity_received: string }[]>([]);

  // transfers
  const [transfers, setTransfers] = useState<Transfer[]>([]);
  const [showTFForm, setShowTFForm] = useState(false);
  const [transferSearch, setTransferSearch] = useState("");
  const [tfSource, setTFSource] = useState(""); const [tfDest, setTFDest] = useState(""); const [tfNotes, setTFNotes] = useState("");
  const [tfLines, setTFLines] = useState<{ product_id: string; quantity_sent: string }[]>([{ product_id: "", quantity_sent: "1" }]);
  const [tfDetail, setTFDetail] = useState<TransferDetail | null>(null); const [showTFDrawer, setShowTFDrawer] = useState(false);
  const [handoverName, setHandoverName] = useState(""); const [handoverPhone, setHandoverPhone] = useState("");
  const [receiveLines, setReceiveLines] = useState<{ line_id: string; quantity_received: string; condition: string; notes: string }[]>([]);
  const [tfStatusFilter, setTFStatusFilter] = useState("all");

  // stock + products
  const [showProduct, setShowProduct] = useState(false);
  const [showAdjustment, setShowAdjustment] = useState(false);
  const [showCategory, setShowCategory] = useState(false);
  const [search, setSearch] = useState("");
  const [typeFilter, setTypeFilter] = useState("all");
  const [categoryFilter, setCategoryFilter] = useState("all");
  const [warehouseFilter, setWarehouseFilter] = useState("all");
  const [branchFilter, setBranchFilter] = useState("all");
  const [productSearch, setProductSearch] = useState("");
  const [productStatus, setProductStatus] = useState("all");
  const [name, setName] = useState("");
  const [type, setType] = useState("consumable");
  const [sku, setSku] = useState("");
  const [minimum, setMinimum] = useState("0");
  const [unit, setUnit] = useState("Pieces");
  const [customUnit, setCustomUnit] = useState("");
  const [costMinor, setCostMinor] = useState("");
  const [sellingPrice, setSellingPrice] = useState("");
  const [taxInclusive, setTaxInclusive] = useState(false);
  const [selectedCategoryId, setSelectedCategoryId] = useState("");
  const [productId, setProductId] = useState("");
  const [branchId, setBranchId] = useState("");
  const [delta, setDelta] = useState("");
  const [reason, setReason] = useState("");
  const [categoryName, setCategoryName] = useState("");
  const [categorySlug, setCategorySlug] = useState("");
  const [categorySlugEdited, setCategorySlugEdited] = useState(false);

  const toast = useToast();
  const confirm = useConfirm();
  const can = (p: string) => permissions.includes(p);

  const load = useCallback(async () => {
    setLoading(true); setError(null);
    const [sessResult, productResult, stockResult, branchResult, categoryResult] = await Promise.allSettled([
      api<Session>("/api/v1/auth/me"),
      api<Product[]>("/api/v1/inventory/products?limit=100"),
      api<Stock[]>("/api/v1/inventory/stock"),
      api<Branch[]>("/api/v1/branches?limit=100"),
      api<Category[]>("/api/v1/inventory/categories"),
    ]);
    if (sessResult.status === "fulfilled") {
      setSession(sessResult.value); setPermissions(sessResult.value.permissions ?? []);
    }
    const productRows = productResult.status === "fulfilled" ? (productResult.value ?? []) : [];
    const stockRows = stockResult.status === "fulfilled" ? (stockResult.value ?? []) : [];
    const branchRows = branchResult.status === "fulfilled" ? (branchResult.value ?? []) : [];
    const categoryRows = categoryResult.status === "fulfilled" ? (categoryResult.value ?? []) : [];
    setProducts(productRows); setStock(stockRows); setBranches(branchRows); setCategories(categoryRows);
    if (!productId && productRows[0]) setProductId(productRows[0].id);
    if (!branchId && branchRows[0]) setBranchId(branchRows[0].id);
    const failed = [sessResult, productResult, stockResult, branchResult].filter((r) => r.status === "rejected");
    if (failed.length > 0) setError(errorMessage((failed[0] as PromiseRejectedResult).reason, "Some inventory data could not be loaded."));
    setLoading(false);
  }, [branchId, productId]);

  const loadSuppliers = useCallback(async () => {
    try { const page = await apiPage<Supplier>("/api/v1/suppliers?status=all&limit=100"); setSuppliers(page.data); } catch { /* ignore */ }
  }, []);
  const loadWarehouses = useCallback(async () => {
    try { const page = await apiPage<Warehouse>("/api/v1/warehouses?status=all&limit=100"); setWarehouses(page.data); } catch { /* ignore */ }
  }, []);
  const loadPurchases = useCallback(async () => {
    try { const page = await apiPage<PurchaseOrder>("/api/v1/purchases?limit=100"); setPurchases(page.data); } catch { /* ignore */ }
  }, []);
  const loadTransfers = useCallback(async () => {
    try {
      const url = tfStatusFilter === "all" ? "/api/v1/transfers?limit=100" : `/api/v1/transfers?status=${tfStatusFilter}&limit=100`;
      const page = await apiPage<Transfer>(url);
      setTransfers(page.data);
    } catch { /* ignore */ }
  }, [tfStatusFilter]);

  useEffect(() => { void load(); }, [load]);
  useEffect(() => { if (tab === "Suppliers") void loadSuppliers(); }, [tab, loadSuppliers]);
  useEffect(() => { if (tab === "Stock" || tab === "Warehouses" || tab === "Purchases" || tab === "Transfers") void loadWarehouses(); }, [tab, loadWarehouses]);
  useEffect(() => { if (tab === "Purchases") void loadPurchases(); }, [tab, loadPurchases]);
  useEffect(() => { if (tab === "Transfers") void loadTransfers(); }, [tab, loadTransfers]);

  /* ── stock helpers ──────────────────────────────────────────────── */

  const filteredStock = useMemo(() => {
    let result = stock;
    if (search) { const q = search.toLowerCase(); result = result.filter((s) => s.product_name.toLowerCase().includes(q) || s.branch_name.toLowerCase().includes(q) || (s.warehouse_name ?? "").toLowerCase().includes(q)); }
    if (branchFilter !== "all") result = result.filter((s) => s.branch_id === branchFilter);
    if (typeFilter !== "all") result = result.filter((s) => s.product_type === typeFilter);
    if (categoryFilter !== "all") result = result.filter((s) => s.category_id === categoryFilter);
    if (warehouseFilter !== "all") result = result.filter((s) => s.warehouse_id === warehouseFilter);
    return result;
  }, [stock, search, branchFilter, typeFilter, categoryFilter, warehouseFilter]);

  const productTypes = useMemo(() => {
    const types = new Set(stock.map((s) => s.product_type).filter(Boolean));
    return Array.from(types).sort() as string[];
  }, [stock]);

  const categoryMap = useMemo(() => {
    const m = new Map<string, string>();
    for (const c of categories) m.set(c.id, c.name);
    return m;
  }, [categories]);

  const lowCount = stock.filter((item) => item.low_stock).length;

  const visibleProducts = useMemo(() => {
    const q = productSearch.trim().toLowerCase();
    return products.filter((p) => {
      if (productStatus !== "all" && p.status !== productStatus) return false;
      if (!q) return true;
      const category = p.category_id ? categoryMap.get(p.category_id) ?? "" : "";
      return [p.name, p.sku ?? "", p.product_type ?? "", category].join(" ").toLowerCase().includes(q);
    });
  }, [products, productSearch, productStatus, categoryMap]);

  const visibleSuppliers = useMemo(() => {
    const q = supplierSearch.trim().toLowerCase();
    return suppliers.filter((s) => {
      if (supplierStatus !== "all" && s.status !== supplierStatus) return false;
      if (!q) return true;
      return [s.name, s.contact_name ?? "", s.email ?? "", s.phone ?? "", s.notes ?? ""].join(" ").toLowerCase().includes(q);
    });
  }, [suppliers, supplierSearch, supplierStatus]);

  const visibleWarehouses = useMemo(() => {
    const q = warehouseSearch.trim().toLowerCase();
    return warehouses.filter((w) => {
      if (warehouseStatus !== "all" && w.status !== warehouseStatus) return false;
      if (!q) return true;
      return [w.name, w.code, w.branch_name, w.warehouse_type, w.contact_name ?? "", w.contact_phone ?? ""].join(" ").toLowerCase().includes(q);
    });
  }, [warehouses, warehouseSearch, warehouseStatus]);

  const visiblePurchases = useMemo(() => {
    const q = purchaseSearch.trim().toLowerCase();
    return purchases.filter((po) => {
      if (purchaseStatus !== "all" && po.status !== purchaseStatus) return false;
      if (!q) return true;
      return [po.order_number, po.supplier_name, po.warehouse_name, po.status].join(" ").toLowerCase().includes(q);
    });
  }, [purchases, purchaseSearch, purchaseStatus]);

  const visibleTransfers = useMemo(() => {
    const q = transferSearch.trim().toLowerCase();
    return transfers.filter((tf) => {
      if (!q) return true;
      return [tf.transfer_number, tf.source_warehouse_name, tf.destination_warehouse_name, tf.initiated_by_name, tf.driver_name ?? "", tf.status].join(" ").toLowerCase().includes(q);
    });
  }, [transfers, transferSearch]);

  /* ── product actions ───────────────────────────────────────────── */

  async function createProduct(event: FormEvent<HTMLFormElement>) {
    event.preventDefault(); setBusy(true);
    try {
      const effectiveUnit = unit === "custom" ? customUnit : unit;
      await post("/api/v1/inventory/products", { name, sku: sku || null, product_type: type || null, unit: effectiveUnit, minimum_stock: minimum, category_id: selectedCategoryId || null, cost_minor: costMinor ? Math.round(Number(costMinor) * 100) : null, selling_price_minor: sellingPrice ? Math.round(Number(sellingPrice) * 100) : null, tax_inclusive: taxInclusive });
      setName(""); setSku(""); setMinimum("0"); setUnit("Pieces"); setCustomUnit(""); setCostMinor(""); setSellingPrice(""); setTaxInclusive(false); setSelectedCategoryId("");
      setShowProduct(false); toast.success("Product added."); await load();
    } catch (r) { toast.error(errorMessage(r, "The product could not be created.")); } finally { setBusy(false); }
  }

  async function adjustStock(event: FormEvent<HTMLFormElement>) {
    event.preventDefault(); setBusy(true);
    try {
      await post("/api/v1/inventory/adjustments", { product_id: productId, branch_id: branchId, delta, reason });
      setDelta(""); setReason(""); setShowAdjustment(false); toast.success("Stock adjusted."); await load();
    } catch (r) { toast.error(errorMessage(r, "The stock adjustment could not be saved.")); } finally { setBusy(false); }
  }

  async function toggleProductStatus(product: Product) {
    const newStatus = product.status === "active" ? "archived" : "active";
    const ok = await confirm({ message: `${newStatus === "archived" ? "Archive" : "Reactivate"} "${product.name}"?`, danger: newStatus === "archived" });
    if (!ok) return; setBusy(true);
    try {
      await api(`/api/v1/inventory/products/${product.id}/status`, { method: "POST", headers: writeHeaders(), body: JSON.stringify({ status: newStatus }) });
      toast.success(`Product ${newStatus === "archived" ? "archived" : "reactivated"}.`); await load();
    } catch (r) { toast.error(errorMessage(r, "The product status could not be changed.")); } finally { setBusy(false); }
  }

  async function createCategory(event: FormEvent<HTMLFormElement>) {
    event.preventDefault(); setBusy(true);
    try {
      await post("/api/v1/inventory/categories", { name: categoryName.trim(), slug: categorySlug });
      setCategoryName(""); setCategorySlug(""); setCategorySlugEdited(false); toast.success("Category created."); await load();
    } catch (r) { toast.error(errorMessage(r, "The category could not be created.")); } finally { setBusy(false); }
  }

  async function deleteCategory(id: string, categoryDisplayName: string) {
    const ok = await confirm({ message: `Delete category "${categoryDisplayName}"? Products in this category will become uncategorized.`, danger: true });
    if (!ok) return; setBusy(true);
    try {
      await api(`/api/v1/inventory/categories/${id}`, { method: "DELETE", headers: writeHeaders() });
      toast.success("Category deleted."); await load();
    } catch (r) { toast.error(errorMessage(r, "The category could not be deleted.")); } finally { setBusy(false); }
  }

  /* ── supplier actions ──────────────────────────────────────────── */

  async function createSupplier(event: FormEvent<HTMLFormElement>) {
    event.preventDefault(); setBusy(true);
    try {
      await post("/api/v1/suppliers", { name: sName, contact_name: sContact || null, email: sEmail || null, phone: sPhone || null, notes: sNotes || null });
      setSName(""); setSContact(""); setSEmail(""); setSPhone(""); setSNotes("");
      setShowSupplierForm(false); toast.success("Supplier added."); await loadSuppliers();
    } catch (r) { toast.error(errorMessage(r, "Supplier could not be created.")); } finally { setBusy(false); }
  }

  async function toggleSupplierStatus(s: Supplier) {
    const newStatus = s.status === "active" ? "archived" : "active";
    const ok = await confirm({ message: `${newStatus === "archived" ? "Archive" : "Reactivate"} supplier "${s.name}"?`, danger: newStatus === "archived" });
    if (!ok) return; setBusy(true);
    try {
      await post(`/api/v1/suppliers/${s.id}/status`, { status: newStatus });
      toast.success(`Supplier ${newStatus === "archived" ? "archived" : "reactivated"}.`); await loadSuppliers();
    } catch (r) { toast.error(errorMessage(r, "Status could not be changed.")); } finally { setBusy(false); }
  }

  /* ── warehouse actions ─────────────────────────────────────────── */

  async function createWarehouse(event: FormEvent<HTMLFormElement>) {
    event.preventDefault(); setBusy(true);
    try {
      await post("/api/v1/warehouses", { name: wName, code: wCode, branch_id: wBranch, warehouse_type: wType, contact_name: wContactName || null, contact_phone: wContactPhone || null });
      setWName(""); setWCode(""); setWBranch(""); setWType("warehouse"); setWContactName(""); setWContactPhone("");
      setShowWarehouseForm(false); toast.success("Warehouse added."); await loadWarehouses();
    } catch (r) { toast.error(errorMessage(r, "Warehouse could not be created.")); } finally { setBusy(false); }
  }

  async function toggleWarehouseStatus(w: Warehouse) {
    const newStatus = w.status === "active" ? "archived" : "active";
    const ok = await confirm({ message: `${newStatus === "archived" ? "Archive" : "Reactivate"} warehouse "${w.name}"?`, danger: newStatus === "archived" });
    if (!ok) return; setBusy(true);
    try {
      await post(`/api/v1/warehouses/${w.id}/status`, { status: newStatus });
      toast.success(`Warehouse ${newStatus === "archived" ? "archived" : "reactivated"}.`); await loadWarehouses();
    } catch (r) { toast.error(errorMessage(r, "Status could not be changed.")); } finally { setBusy(false); }
  }

  /* ── purchase order actions ────────────────────────────────────── */

  async function createPO(event: FormEvent<HTMLFormElement>) {
    event.preventDefault(); setBusy(true);
    try {
      const lines = poLines.filter((l) => l.product_id).map((l) => ({ product_id: l.product_id, quantity_ordered: l.quantity_ordered, unit_cost_minor: Math.round(Number(l.unit_cost_minor) * 100) }));
      await post("/api/v1/purchases", { supplier_id: poSupplier, warehouse_id: poWarehouse, notes: poNotes || null, lines });
      setPOSupplier(""); setPOWarehouse(""); setPONotes(""); setPOLines([{ product_id: "", quantity_ordered: "1", unit_cost_minor: "0" }]);
      setShowPOForm(false); toast.success("Purchase order created."); await loadPurchases();
    } catch (r) { toast.error(errorMessage(r, "Purchase order could not be created.")); } finally { setBusy(false); }
  }

  async function openPODetail(id: string) {
    try {
      const detail = await api<PurchaseOrderDetail>(`/api/v1/purchases/${id}`);
      setPODetail(detail);
      setPOReceiveLines(detail.lines.map((l) => ({ line_id: l.id, quantity_received: l.quantity_ordered })));
      setShowPODrawer(true);
    } catch (r) { toast.error(errorMessage(r, "Could not load purchase order.")); }
  }

  async function orderPO() {
    if (!poDetail) return; setBusy(true);
    try {
      await post(`/api/v1/purchases/${poDetail.id}/order`, { expected_version: poDetail.version });
      toast.success("Purchase order marked as ordered."); setShowPODrawer(false); await loadPurchases();
    } catch (r) { toast.error(errorMessage(r, "Could not mark as ordered.")); } finally { setBusy(false); }
  }

  async function receivePO() {
    if (!poDetail) return; setBusy(true);
    try {
      const lines = poReceiveLines.map((l) => ({ line_id: l.line_id, quantity_received: l.quantity_received }));
      await post(`/api/v1/purchases/${poDetail.id}/receive`, { expected_version: poDetail.version, lines });
      toast.success("Goods received and stock updated."); setShowPODrawer(false); await loadPurchases(); await load();
    } catch (r) { toast.error(errorMessage(r, "Could not receive goods.")); } finally { setBusy(false); }
  }

  async function cancelPO() {
    if (!poDetail) return;
    const ok = await confirm({ message: `Cancel purchase order ${poDetail.order_number}?`, danger: true });
    if (!ok) return; setBusy(true);
    try {
      await post(`/api/v1/purchases/${poDetail.id}/cancel`, { expected_version: poDetail.version });
      toast.success("Purchase order cancelled."); setShowPODrawer(false); await loadPurchases();
    } catch (r) { toast.error(errorMessage(r, "Could not cancel.")); } finally { setBusy(false); }
  }

  /* ── transfer actions ──────────────────────────────────────────── */

  async function createTransfer(event: FormEvent<HTMLFormElement>) {
    event.preventDefault(); setBusy(true);
    try {
      const lines = tfLines.filter((l) => l.product_id).map((l) => ({ product_id: l.product_id, quantity_sent: l.quantity_sent }));
      await post("/api/v1/transfers", { source_warehouse_id: tfSource, destination_warehouse_id: tfDest, notes: tfNotes || null, lines });
      setTFSource(""); setTFDest(""); setTFNotes(""); setTFLines([{ product_id: "", quantity_sent: "1" }]);
      setShowTFForm(false); toast.success("Transfer created."); await loadTransfers();
    } catch (r) { toast.error(errorMessage(r, "Transfer could not be created.")); } finally { setBusy(false); }
  }

  async function openTFDetail(id: string) {
    try {
      const detail = await api<TransferDetail>(`/api/v1/transfers/${id}`);
      setTFDetail(detail);
      setReceiveLines(detail.lines.map((l) => ({ line_id: l.id, quantity_received: l.quantity_sent, condition: "good", notes: "" })));
      setHandoverName(""); setHandoverPhone("");
      setShowTFDrawer(true);
    } catch (r) { toast.error(errorMessage(r, "Could not load transfer.")); }
  }

  async function handoverTransfer() {
    if (!tfDetail) return; setBusy(true);
    try {
      await post(`/api/v1/transfers/${tfDetail.id}/handover`, { expected_version: tfDetail.version, driver_name: handoverName, driver_phone: handoverPhone || null });
      toast.success("Transfer dispatched."); setShowTFDrawer(false); await loadTransfers();
    } catch (r) { toast.error(errorMessage(r, "Could not dispatch transfer.")); } finally { setBusy(false); }
  }

  async function receiveTransfer() {
    if (!tfDetail) return; setBusy(true);
    try {
      const lines = receiveLines.map((l) => ({ line_id: l.line_id, quantity_received: l.quantity_received, condition: l.condition, notes: l.notes || null }));
      await post(`/api/v1/transfers/${tfDetail.id}/receive`, { expected_version: tfDetail.version, lines });
      toast.success("Transfer received. Stock updated."); setShowTFDrawer(false); await loadTransfers(); await load();
    } catch (r) { toast.error(errorMessage(r, "Could not receive transfer.")); } finally { setBusy(false); }
  }

  async function cancelTransfer() {
    if (!tfDetail) return;
    const ok = await confirm({ message: `Cancel transfer ${tfDetail.transfer_number}?`, danger: true });
    if (!ok) return; setBusy(true);
    try {
      const reason = window.prompt("Cancellation reason:");
      if (!reason) { setBusy(false); return; }
      await post(`/api/v1/transfers/${tfDetail.id}/cancel`, { expected_version: tfDetail.version, reason });
      toast.success("Transfer cancelled."); setShowTFDrawer(false); await loadTransfers();
    } catch (r) { toast.error(errorMessage(r, "Could not cancel.")); } finally { setBusy(false); }
  }

  function printTransfer() {
    window.print();
  }

  /* ── active warehouses for dropdowns ───────────────────────────── */
  const activeWarehouses = useMemo(() => warehouses.filter((w) => w.status === "active"), [warehouses]);
  const activeSuppliers = useMemo(() => suppliers.filter((s) => s.status === "active"), [suppliers]);
  const activeProducts = useMemo(() => products.filter((p) => p.status === "active"), [products]);

  const transferStage = (status: string) => status === "received" ? 3 : status === "handover_for_transit" ? 2 : status === "cancelled" ? 4 : 1;

  /* ── tab permission check ──────────────────────────────────────── */
  const canInventory = can("inventory.read") || can("inventory.manage");
  const canManage = can("inventory.manage");
  const tabVisible = (t: Tab): boolean => {
    switch (t) {
      case "Suppliers": return can("supplier.read") || can("supplier.manage") || canInventory;
      case "Purchases": return can("purchase.read") || can("purchase.manage") || canInventory;
      case "Warehouses": return can("warehouse.read") || can("warehouse.manage") || canInventory;
      case "Transfers": return can("transfer.read") || can("transfer.manage") || canInventory;
      default: return true;
    }
  };

  const refresh = () => {
    void load();
    if (tab === "Suppliers") void loadSuppliers();
    if (tab === "Warehouses") void loadWarehouses();
    if (tab === "Purchases") void loadPurchases();
    if (tab === "Transfers") void loadTransfers();
  };

  /* ── render ────────────────────────────────────────────────────── */

  return <main className="workspace-page inventory-page">
    <div className="workspace-page-header">
      <div>
        <p className="eyebrow">OPERATIONS</p>
        <h1>Know what is <em>running low.</em></h1>
        <p className="workspace-page-intro">Products, stock, suppliers, purchases, warehouses, and transfers — the whole supply chain in one workspace.</p>
      </div>
      <div className="header-actions">
        <button className="button button-secondary" onClick={refresh} disabled={loading}>Refresh <span>&#x21bb;</span></button>
      </div>
    </div>

    {error && <div className="workspace-alert" role="alert"><strong>{error}</strong><button className="ghost-button" onClick={() => void load()}>Try again <span>&rarr;</span></button></div>}

    <div className="inv-tabs" role="tablist">
      {TABS.filter(tabVisible).map((t) => <button key={t} role="tab" aria-selected={tab === t} onClick={() => setTab(t)}>{t}</button>)}
    </div>

    {/* ── STOCK ─────────────────────────────────────────────────── */}
    {tab === "Stock" && <div className="inv-stack">
      <div className="inv-stats">
        <div className="inv-stat is-dark"><p className="eyebrow">LOW STOCK</p><strong>{lowCount}</strong><small>Branch records at or below their minimum</small></div>
        <div className="inv-stat"><p className="eyebrow">PRODUCTS</p><strong>{products.length}</strong><small>Items in your catalog</small></div>
        <div className="inv-stat"><p className="eyebrow">BRANCH STOCK</p><strong>{stock.length}</strong><small>Tracked stock records</small></div>
      </div>

      {canManage && <div className="inv-toolbar">
        <div className="inv-toolbar-end" style={{ marginLeft: 0 }}>
          <button className="button button-secondary" onClick={() => setShowCategory((v) => !v)}>Categories</button>
          <button className="button button-secondary" onClick={() => setShowAdjustment((v) => !v)}>Adjust stock</button>
        </div>
      </div>}

      {showCategory && <form className="inv-form" onSubmit={createCategory}>
        <div className="inv-form-head">
          <div><p className="eyebrow">CATEGORIES</p><h3>Organize your inventory.</h3><p>Group products so stock and reports stay readable.</p></div>
          <span className="inv-count">{categories.length} {categories.length === 1 ? "category" : "categories"}</span>
        </div>
        <div className="inv-form-body">
          {categories.length > 0 && <div className="inv-list">
            {categories.map((c) => <article className="inv-row" key={c.id}>
              <div className="inv-mark">{mark(c.name, 2)}</div>
              <div className="inv-main">
                <div className="inv-title"><h3>{c.name}</h3></div>
                <div className="inv-tags"><span className="inv-tag">{c.slug}</span></div>
              </div>
              <div className="inv-row-end">
                <div className="inv-actions"><button type="button" className="text-control danger-control" disabled={busy} onClick={() => void deleteCategory(c.id, c.name)}>Delete</button></div>
              </div>
            </article>)}
          </div>}
          <div className="form-grid">
            <label>Name<input required maxLength={100} value={categoryName} onChange={(e) => { setCategoryName(e.target.value); if (!categorySlugEdited) setCategorySlug(slugify(e.target.value)); }} placeholder="Instruments" /></label>
            <label>Slug<input required value={categorySlug} onChange={(e) => { setCategorySlug(slugify(e.target.value)); setCategorySlugEdited(true); }} placeholder="instruments" pattern="^[a-z0-9][a-z0-9-]*$" /><span className="field-optional">lowercase · auto-filled</span></label>
          </div>
        </div>
        <div className="inv-form-foot"><button className="button button-primary" type="submit" disabled={busy || !categoryName.trim() || !categorySlug}>{busy ? "Saving…" : "Add category"}</button></div>
      </form>}

      {showAdjustment && <form className="inv-form" onSubmit={adjustStock}>
        <div className="inv-form-head"><div><p className="eyebrow">STOCK ADJUSTMENT</p><h3>Leave a clear trail.</h3><p>Every change is recorded with a reason and the staff member who made it.</p></div></div>
        <div className="inv-form-body">
          <div className="form-grid">
            <label>Product<select required value={productId} onChange={(e) => setProductId(e.target.value)}><option value="">Choose product</option>{products.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}</select></label>
            <label>Branch<select required value={branchId} onChange={(e) => setBranchId(e.target.value)}><option value="">Choose branch</option>{branches.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}</select></label>
            <label>Change quantity<input required type="number" step="0.001" value={delta} onChange={(e) => setDelta(e.target.value)} placeholder="+10 or -2" /></label>
            <label className="field-wide">Reason<input required value={reason} onChange={(e) => setReason(e.target.value)} placeholder="New delivery / damaged stock" /></label>
          </div>
        </div>
        <div className="inv-form-foot"><button className="button button-primary" type="submit" disabled={busy || !productId || !branchId}>{busy ? "Saving…" : "Save adjustment"}</button></div>
      </form>}

      <section className="inv-panel">
        <PanelHeading eyebrow="STOCK LEVELS" title="What is on hand." note="Filter by branch, warehouse, type or category." count={loading ? "Syncing" : `${filteredStock.length} record${filteredStock.length === 1 ? "" : "s"}`} />
        {stock.length > 0 && <div className="inv-toolbar">
          <div className="inv-search"><input type="search" aria-label="Search stock" placeholder="Search products, branches, warehouses…" value={search} onChange={(e) => setSearch(e.target.value)} /></div>
          {branches.length > 1 && <select className="inv-select" aria-label="Filter by branch" value={branchFilter} onChange={(e) => { setBranchFilter(e.target.value); setWarehouseFilter("all"); }}>
            <option value="all">All branches</option>
            {branches.map((b) => <option key={b.id} value={b.id}>{b.name}</option>)}
          </select>}
          {activeWarehouses.length > 0 && <select className="inv-select" aria-label="Filter by warehouse" value={warehouseFilter} onChange={(e) => setWarehouseFilter(e.target.value)}>
            <option value="all">All warehouses</option>
            {(branchFilter !== "all" ? activeWarehouses.filter((w) => w.branch_id === branchFilter) : activeWarehouses).map((w) => <option key={w.id} value={w.id}>{w.name} ({w.branch_name})</option>)}
          </select>}
          <div className="inv-chips" role="group" aria-label="Filter by type">
            <button className="inv-chip" type="button" aria-pressed={typeFilter === "all"} onClick={() => setTypeFilter("all")}>All types</button>
            {productTypes.map((t) => <button key={t} className="inv-chip" type="button" aria-pressed={typeFilter === t} onClick={() => setTypeFilter(t)}>{t}</button>)}
          </div>
          {categories.length > 0 && <div className="inv-chips" role="group" aria-label="Filter by category">
            <button className="inv-chip" type="button" aria-pressed={categoryFilter === "all"} onClick={() => setCategoryFilter("all")}>All categories</button>
            {categories.map((c) => <button key={c.id} className="inv-chip" type="button" aria-pressed={categoryFilter === c.id} onClick={() => setCategoryFilter(c.id)}>{c.name}</button>)}
          </div>}
        </div>}
        {loading && <Empty title="Loading stock" note="Checking your authorized branches…" />}
        {!loading && filteredStock.length === 0 && <Empty
          title={search || branchFilter !== "all" || typeFilter !== "all" || categoryFilter !== "all" || warehouseFilter !== "all" ? "No matching stock records" : "No stock records yet"}
          note={search || branchFilter !== "all" || typeFilter !== "all" || categoryFilter !== "all" || warehouseFilter !== "all" ? "Clear the filters or try a different search." : "Add a product, then record its first stock adjustment."} />}
        {!loading && filteredStock.length > 0 && <div className="inv-list">
          {filteredStock.map((item) => <article className={`inv-row${item.low_stock ? " is-low" : ""}`} key={item.id}>
            <div className={`inv-mark${item.low_stock ? " is-low" : ""}`}>{mark(item.product_name, 2)}</div>
            <div className="inv-main">
              <div className="inv-title"><h3>{item.product_name}</h3>{item.low_stock && <span className="pipeline-status status-lost">Low stock</span>}</div>
              <div className="inv-tags">
                <span className="inv-tag">{item.branch_name}</span>
                {item.warehouse_name && <span className="inv-tag">{item.warehouse_name}</span>}
                {item.product_type && <span className="inv-tag">{label(item.product_type)}</span>}
                {item.category_id && categoryMap.has(item.category_id) && <span className="inv-tag">{categoryMap.get(item.category_id)}</span>}
              </div>
              <small className="inv-sub">Minimum {item.minimum_stock} {item.unit}</small>
            </div>
            <div className="inv-row-end">
              <div className="inv-figures"><div className="inv-figure"><b>{item.quantity}</b><small>{item.unit} on hand</small></div></div>
            </div>
          </article>)}
        </div>}
      </section>
    </div>}

    {/* ── PRODUCTS ──────────────────────────────────────────────── */}
    {tab === "Products" && <div className="inv-stack">
      <div className="inv-stats">
        <div className="inv-stat is-dark"><p className="eyebrow">CATALOG</p><strong>{products.length}</strong><small>Products across every branch</small></div>
        <div className="inv-stat"><p className="eyebrow">ACTIVE</p><strong>{products.filter((p) => p.status === "active").length}</strong><small>Available to dispense and bill</small></div>
        <div className="inv-stat"><p className="eyebrow">ARCHIVED</p><strong>{products.filter((p) => p.status === "archived").length}</strong><small>Hidden from new entries</small></div>
      </div>

      <div className="inv-toolbar">
        <div className="inv-search"><input type="search" aria-label="Search products" placeholder="Search name, SKU, category…" value={productSearch} onChange={(e) => setProductSearch(e.target.value)} /></div>
        <div className="inv-chips" role="group" aria-label="Filter products by status">
          {["all", "active", "archived"].map((s) => <button key={s} className="inv-chip" type="button" aria-pressed={productStatus === s} onClick={() => setProductStatus(s)}>{s === "all" ? "All" : label(s)}</button>)}
        </div>
        {can("inventory.manage") && <div className="inv-toolbar-end"><button className="button button-primary" onClick={() => setShowProduct((v) => !v)}>{showProduct ? "Close" : "New product"}</button></div>}
      </div>

      {showProduct && <form className="inv-form" onSubmit={createProduct}>
        <div className="inv-form-head"><div><p className="eyebrow">NEW ITEM</p><h3>Add something the clinic relies on.</h3><p>Minimum stock drives the low-stock alert on the Stock tab.</p></div></div>
        <div className="inv-form-body">
          <div className="form-grid">
            <label>Name<input required value={name} onChange={(e) => setName(e.target.value)} placeholder="Nitrile gloves" /></label>
            <label>SKU <span className="field-optional">optional</span><input value={sku} onChange={(e) => setSku(e.target.value)} placeholder="GLOVE-M" /></label>
            <label>Type<select value={type} onChange={(e) => setType(e.target.value)}><option value="product">Product</option><option value="medicine">Medicine</option><option value="consumable">Consumable</option><option value="material">Material</option></select></label>
            <label>Category <span className="field-optional">optional</span><select value={selectedCategoryId} onChange={(e) => setSelectedCategoryId(e.target.value)}><option value="">No category</option>{categories.map((c) => <option key={c.id} value={c.id}>{c.name}</option>)}</select></label>
            <label>Unit<select value={unit} onChange={(e) => setUnit(e.target.value)}>{UNIT_OPTIONS.map((u) => <option key={u} value={u}>{u}</option>)}<option value="custom">Custom…</option></select></label>
            {unit === "custom" && <label>Custom unit<input required value={customUnit} onChange={(e) => setCustomUnit(e.target.value)} maxLength={40} placeholder="Enter unit name" /></label>}
            <label>Minimum stock<input type="number" min="0" step="0.001" value={minimum} onChange={(e) => setMinimum(e.target.value)} /></label>
            <label>Purchase price <span className="field-optional">optional</span><input type="number" min="0" step="0.01" value={costMinor} onChange={(e) => setCostMinor(e.target.value)} placeholder="0.00" /></label>
            <label>Selling price <span className="field-optional">optional</span><input type="number" min="0" step="0.01" value={sellingPrice} onChange={(e) => setSellingPrice(e.target.value)} placeholder="0.00" /></label>
            <label className="form-check"><input type="checkbox" checked={taxInclusive} onChange={(e) => setTaxInclusive(e.target.checked)} /> Tax inclusive</label>
          </div>
        </div>
        <div className="inv-form-foot"><button className="button button-primary" type="submit" disabled={busy}>{busy ? "Saving…" : "Add product"}</button></div>
      </form>}

      <section className="inv-panel">
        <PanelHeading eyebrow="PRODUCT CATALOG" title="All registered items." note="Archive an item to keep its history but hide it from new stock and bills." count={`${visibleProducts.length} item${visibleProducts.length === 1 ? "" : "s"}`} />
        {products.length === 0 && <Empty title="No products yet" note="Add your first product to start tracking stock, purchases and transfers." />}
        {products.length > 0 && visibleProducts.length === 0 && <Empty title="No matching products" note="Clear the search or status filter to see the full catalog." />}
        {visibleProducts.length > 0 && <div className="inv-list">
          {visibleProducts.map((item) => <article className="inv-row" key={item.id}>
            <div className="inv-mark">{mark(item.sku ?? item.name, 3)}</div>
            <div className="inv-main">
              <div className="inv-title"><h3>{item.name}</h3></div>
              <div className="inv-tags">
                <span className="inv-tag">{label(item.product_type ?? "uncategorized")}</span>
                {item.category_id && categoryMap.has(item.category_id) && <span className="inv-tag">{categoryMap.get(item.category_id)}</span>}
                {item.sku && <span className="inv-tag">{item.sku}</span>}
                <span className="inv-tag">min {item.minimum_stock} {item.unit}</span>
                {item.tax_inclusive && <span className="inv-tag">tax incl.</span>}
              </div>
            </div>
            <div className="inv-row-end">
              <div className="inv-figures">
                {item.selling_price_minor != null && <div className="inv-figure"><b>{money(item.selling_price_minor, item.currency ?? "PKR")}</b><small>selling</small></div>}
                {item.cost_minor != null && <div className="inv-figure"><b>{money(item.cost_minor, item.currency ?? "PKR")}</b><small>cost</small></div>}
              </div>
              <div className="inv-actions">
                <StatusBadge status={item.status} />
                {can("inventory.manage") && <button className="text-control" disabled={busy} onClick={() => void toggleProductStatus(item)}>{item.status === "active" ? "Archive" : "Reactivate"}</button>}
              </div>
            </div>
          </article>)}
        </div>}
      </section>
    </div>}

    {/* ── SUPPLIERS ─────────────────────────────────────────────── */}
    {tab === "Suppliers" && <div className="inv-stack">
      <div className="inv-stats">
        <div className="inv-stat is-dark"><p className="eyebrow">SUPPLIERS</p><strong>{suppliers.length}</strong><small>Vendors in your directory</small></div>
        <div className="inv-stat"><p className="eyebrow">ACTIVE</p><strong>{suppliers.filter((s) => s.status === "active").length}</strong><small>Available for purchase orders</small></div>
        <div className="inv-stat"><p className="eyebrow">WITH CONTACT</p><strong>{suppliers.filter((s) => s.email || s.phone).length}</strong><small>Reachable by email or phone</small></div>
      </div>

      <div className="inv-toolbar">
        <div className="inv-search"><input type="search" aria-label="Search suppliers" placeholder="Search vendor, contact, email…" value={supplierSearch} onChange={(e) => setSupplierSearch(e.target.value)} /></div>
        <div className="inv-chips" role="group" aria-label="Filter suppliers by status">
          {["all", "active", "archived"].map((s) => <button key={s} className="inv-chip" type="button" aria-pressed={supplierStatus === s} onClick={() => setSupplierStatus(s)}>{s === "all" ? "All" : label(s)}</button>)}
        </div>
        {(can("supplier.manage") || canManage) && <div className="inv-toolbar-end"><button className="button button-primary" onClick={() => setShowSupplierForm((v) => !v)}>{showSupplierForm ? "Close" : "New supplier"}</button></div>}
      </div>

      {showSupplierForm && <form className="inv-form" onSubmit={createSupplier}>
        <div className="inv-form-head"><div><p className="eyebrow">NEW SUPPLIER</p><h3>Add a vendor.</h3><p>Suppliers appear in the purchase order form once active.</p></div></div>
        <div className="inv-form-body">
          <div className="form-grid">
            <label>Company name<input required value={sName} onChange={(e) => setSName(e.target.value)} placeholder="Pharma Distributors" /></label>
            <label>Contact person <span className="field-optional">optional</span><input value={sContact} onChange={(e) => setSContact(e.target.value)} placeholder="Ali Khan" /></label>
            <label>Email <span className="field-optional">optional</span><input type="email" value={sEmail} onChange={(e) => setSEmail(e.target.value)} placeholder="ali@pharma.com" /></label>
            <label>Phone <span className="field-optional">optional</span><input value={sPhone} onChange={(e) => setSPhone(e.target.value)} placeholder="03001234567" /></label>
            <label className="field-wide">Notes <span className="field-optional">optional</span><input value={sNotes} onChange={(e) => setSNotes(e.target.value)} placeholder="Payment terms, delivery schedule, etc." /></label>
          </div>
        </div>
        <div className="inv-form-foot"><button className="button button-primary" type="submit" disabled={busy}>{busy ? "Saving…" : "Add supplier"}</button></div>
      </form>}

      <section className="inv-panel">
        <PanelHeading eyebrow="SUPPLIERS" title="Your vendor directory." note="Archive a vendor to stop new purchase orders without losing history." count={`${visibleSuppliers.length} supplier${visibleSuppliers.length === 1 ? "" : "s"}`} />
        {suppliers.length === 0 && <Empty title="No suppliers yet" note="Add your first vendor to start creating purchase orders." />}
        {suppliers.length > 0 && visibleSuppliers.length === 0 && <Empty title="No matching suppliers" note="Clear the search or status filter to see every vendor." />}
        {visibleSuppliers.length > 0 && <div className="inv-list">
          {visibleSuppliers.map((s) => <article className="inv-row" key={s.id}>
            <div className="inv-mark">{initials(s.name)}</div>
            <div className="inv-main">
              <div className="inv-title"><h3>{s.name}</h3></div>
              <div className="inv-tags">
                {[s.contact_name, s.email, s.phone].filter(Boolean).map((value, i) => <span className="inv-tag" key={i}>{value}</span>)}
                {![s.contact_name, s.email, s.phone].some(Boolean) && <span className="inv-tag">No contact info</span>}
                {s.notes && <span className="inv-tag">{s.notes}</span>}
              </div>
              <small className="inv-sub">Added {fmtDate(s.created_at)}</small>
            </div>
            <div className="inv-row-end">
              <div className="inv-actions">
                <StatusBadge status={s.status} />
                {(can("supplier.manage") || canManage) && <button className="text-control" disabled={busy} onClick={() => void toggleSupplierStatus(s)}>{s.status === "active" ? "Archive" : "Reactivate"}</button>}
              </div>
            </div>
          </article>)}
        </div>}
      </section>
    </div>}

    {/* ── PURCHASES ─────────────────────────────────────────────── */}
    {tab === "Purchases" && <div className="inv-stack">
      <div className="inv-stats">
        <div className="inv-stat is-dark"><p className="eyebrow">OPEN ORDERS</p><strong>{purchases.filter((p) => p.status === "draft" || p.status === "ordered" || p.status === "partially_received").length}</strong><small>Draft, ordered or partly received</small></div>
        <div className="inv-stat"><p className="eyebrow">RECEIVED</p><strong>{purchases.filter((p) => p.status === "received").length}</strong><small>Goods already booked into stock</small></div>
        <div className="inv-stat"><p className="eyebrow">ORDER VALUE</p><strong>{money(purchases.reduce((sum, p) => sum + p.total_minor, 0), purchases[0]?.currency ?? "PKR")}</strong><small>Across every listed order</small></div>
      </div>

      <div className="inv-toolbar">
        <div className="inv-search"><input type="search" aria-label="Search purchase orders" placeholder="Search order, supplier, warehouse…" value={purchaseSearch} onChange={(e) => setPurchaseSearch(e.target.value)} /></div>
        <select className="inv-select" aria-label="Filter purchase orders by status" value={purchaseStatus} onChange={(e) => setPurchaseStatus(e.target.value)}>
          <option value="all">All statuses</option>
          {["draft", "ordered", "partially_received", "received", "cancelled"].map((s) => <option key={s} value={s}>{label(s)}</option>)}
        </select>
        {(can("purchase.manage") || canManage) && <div className="inv-toolbar-end"><button className="button button-primary" onClick={() => setShowPOForm((v) => !v)}>{showPOForm ? "Close" : "New purchase order"}</button></div>}
      </div>

      {showPOForm && <form className="inv-form" onSubmit={createPO}>
        <div className="inv-form-head"><div><p className="eyebrow">NEW PURCHASE ORDER</p><h3>Order from a supplier.</h3><p>Receiving an order adds the quantities to the warehouse stock.</p></div></div>
        <div className="inv-form-body">
          {activeSuppliers.length === 0 && <Empty title="No active supplier" note="Add a supplier on the Suppliers tab before creating a purchase order." />}
          {activeWarehouses.length === 0 && <Empty title="No active warehouse" note="Add a warehouse on the Warehouses tab to receive goods." />}
          <div className="form-grid">
            <label>Supplier<select required value={poSupplier} onChange={(e) => setPOSupplier(e.target.value)}><option value="">Choose supplier</option>{activeSuppliers.map((s) => <option key={s.id} value={s.id}>{s.name}</option>)}</select></label>
            <label>Receiving warehouse<select required value={poWarehouse} onChange={(e) => setPOWarehouse(e.target.value)}><option value="">Choose warehouse</option>{activeWarehouses.map((w) => <option key={w.id} value={w.id}>{w.name} ({w.code})</option>)}</select></label>
            <label className="field-wide">Notes <span className="field-optional">optional</span><input value={poNotes} onChange={(e) => setPONotes(e.target.value)} placeholder="Delivery instructions" /></label>
          </div>
          <div className="inv-form-section">
            <div className="inv-form-section-head"><p className="eyebrow">LINE ITEMS</p><span>Unit cost is entered in your currency, not cents.</span></div>
            <div className="inv-lines">
              {poLines.map((line, i) => <div key={i} className="inv-line">
                <label>Product<select required value={line.product_id} onChange={(e) => { const next = [...poLines]; next[i] = { ...next[i], product_id: e.target.value }; setPOLines(next); }}><option value="">Choose product</option>{activeProducts.map((p) => <option key={p.id} value={p.id}>{p.name}</option>)}</select></label>
                <label>Quantity<input required type="number" min="0.001" step="0.001" value={line.quantity_ordered} onChange={(e) => { const next = [...poLines]; next[i] = { ...next[i], quantity_ordered: e.target.value }; setPOLines(next); }} /></label>
                <label>Unit cost<input required type="number" min="0" step="0.01" value={line.unit_cost_minor} onChange={(e) => { const next = [...poLines]; next[i] = { ...next[i], unit_cost_minor: e.target.value }; setPOLines(next); }} /></label>
                <button type="button" className="inv-line-remove" aria-label={`Remove line ${i + 1}`} disabled={poLines.length === 1} onClick={() => setPOLines(poLines.filter((_, j) => j !== i))}>&times;</button>
              </div>)}
            </div>
            <div><button type="button" className="button button-secondary" onClick={() => setPOLines([...poLines, { product_id: "", quantity_ordered: "1", unit_cost_minor: "0" }])}>Add line</button></div>
          </div>
        </div>
        <div className="inv-form-foot"><button className="button button-primary" type="submit" disabled={busy || !poSupplier || !poWarehouse || !poLines.some((l) => l.product_id)}>{busy ? "Saving…" : "Create purchase order"}</button></div>
      </form>}

      <section className="inv-panel">
        <PanelHeading eyebrow="PURCHASE ORDERS" title="Incoming goods." note="Open an order to mark it ordered, receive goods or cancel it." count={`${visiblePurchases.length} order${visiblePurchases.length === 1 ? "" : "s"}`} />
        {purchases.length === 0 && <Empty title="No purchase orders yet" note="Create your first order to start receiving goods into stock." />}
        {purchases.length > 0 && visiblePurchases.length === 0 && <Empty title="No matching orders" note="Clear the search or status filter to see every purchase order." />}
        {visiblePurchases.length > 0 && <div className="inv-list">
          {visiblePurchases.map((po) => <article
            className="inv-row is-clickable"
            key={po.id}
            role="button"
            tabIndex={0}
            onClick={() => void openPODetail(po.id)}
            onKeyDown={(e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); void openPODetail(po.id); } }}
          >
            <div className="inv-mark">{initials(po.supplier_name)}</div>
            <div className="inv-main">
              <div className="inv-title"><h3>{po.supplier_name}</h3><span className="inv-code">{po.order_number}</span></div>
              <div className="inv-tags">
                <span className="inv-tag">{po.warehouse_name}</span>
                <span className="inv-tag">{po.line_count} item{po.line_count === 1 ? "" : "s"}</span>
                <span className="inv-tag">{fmtDate(po.created_at)}</span>
              </div>
            </div>
            <div className="inv-row-end">
              <div className="inv-figures"><div className="inv-figure"><b>{money(po.total_minor, po.currency)}</b><small>order value</small></div></div>
              <div className="inv-actions"><StatusBadge status={po.status} /><span className="text-control" aria-hidden="true">View &rarr;</span></div>
            </div>
          </article>)}
        </div>}
      </section>

      <Drawer open={showPODrawer} onClose={() => setShowPODrawer(false)} title={poDetail?.order_number ?? "Purchase Order"} subtitle="PURCHASE ORDER" width={620}
        footer={poDetail && <div className="inv-actions" style={{ justifyContent: "flex-end", width: "100%" }}>
          {poDetail.status === "draft" && (can("purchase.manage") || canManage) && <><button className="button button-primary" disabled={busy} onClick={() => void orderPO()}>Mark ordered</button><button className="button button-danger" disabled={busy} onClick={() => void cancelPO()}>Cancel order</button></>}
          {(poDetail.status === "ordered" || poDetail.status === "partially_received") && (can("purchase.manage") || canManage) && <button className="button button-danger" disabled={busy} onClick={() => void cancelPO()}>Cancel order</button>}
        </div>}>
        {poDetail && <div className="inv-detail">
          <div className="inv-detail-head">
            <StatusBadge status={poDetail.status} />
            <span className="inv-count">{poDetail.lines.length} line{poDetail.lines.length === 1 ? "" : "s"}</span>
          </div>
          <div className="inv-facts">
            <div className="inv-fact"><span>Supplier</span><strong>{poDetail.supplier_name}</strong></div>
            <div className="inv-fact"><span>Receiving warehouse</span><strong>{poDetail.warehouse_name}</strong></div>
            <div className="inv-fact"><span>Order value</span><strong>{money(poDetail.total_minor, poDetail.currency)}</strong></div>
            <div className="inv-fact"><span>Created</span><strong>{fmtDate(poDetail.created_at)}</strong></div>
            {poDetail.ordered_by_name && <div className="inv-fact"><span>Ordered by</span><strong>{poDetail.ordered_by_name}</strong></div>}
            {poDetail.ordered_at && <div className="inv-fact"><span>Ordered at</span><strong>{fmtDate(poDetail.ordered_at)}</strong></div>}
            {poDetail.received_at && <div className="inv-fact is-wide"><span>Received at</span><strong>{fmtDate(poDetail.received_at)}</strong></div>}
            {poDetail.notes && <div className="inv-fact is-wide"><span>Notes</span><strong>{poDetail.notes}</strong></div>}
          </div>

          <div className="inv-tablewrap">
            <table className="inv-table">
              <thead><tr><th>Product</th><th className="num">Ordered</th><th className="num">Received</th><th className="num">Unit cost</th></tr></thead>
              <tbody>
                {poDetail.lines.map((l) => <tr key={l.id}>
                  <td>{l.product_name}</td>
                  <td className="num">{l.quantity_ordered}</td>
                  <td className="num">{l.quantity_received}</td>
                  <td className="num">{money(l.unit_cost_minor, poDetail.currency)}</td>
                </tr>)}
              </tbody>
            </table>
          </div>

          {(poDetail.status === "ordered" || poDetail.status === "partially_received") && (can("purchase.manage") || canManage) && <div className="inv-form-section">
            <div className="inv-form-section-head"><p className="eyebrow">RECEIVE GOODS</p><span>Defaults to the outstanding quantity.</span></div>
            <div className="inv-receive">
              {poReceiveLines.map((rl, i) => {
                const line = poDetail.lines.find((l) => l.id === rl.line_id);
                return <div className="inv-receive-row" key={rl.line_id}>
                  <span className="inv-check-name">{line?.product_name ?? "Line"}<small>{line ? `${line.quantity_ordered} ordered · ${line.quantity_received} received` : ""}</small></span>
                  <label>Qty received<input type="number" min="0" step="0.001" value={rl.quantity_received} onChange={(e) => { const next = [...poReceiveLines]; next[i] = { ...next[i], quantity_received: e.target.value }; setPOReceiveLines(next); }} /></label>
                </div>;
              })}
            </div>
            <div><button className="button button-primary" disabled={busy} onClick={() => void receivePO()}>{busy ? "Receiving…" : "Receive goods"}</button></div>
          </div>}
        </div>}
      </Drawer>
    </div>}

    {/* ── WAREHOUSES ────────────────────────────────────────────── */}
    {tab === "Warehouses" && <div className="inv-stack">
      <div className="inv-stats">
        <div className="inv-stat is-dark"><p className="eyebrow">LOCATIONS</p><strong>{warehouses.length}</strong><small>Warehouses and stores</small></div>
        <div className="inv-stat"><p className="eyebrow">ACTIVE</p><strong>{warehouses.filter((w) => w.status === "active").length}</strong><small>Accepting stock movements</small></div>
        <div className="inv-stat"><p className="eyebrow">BRANCHES COVERED</p><strong>{new Set(warehouses.map((w) => w.branch_id)).size}</strong><small>Branches with a storage location</small></div>
      </div>

      <div className="inv-toolbar">
        <div className="inv-search"><input type="search" aria-label="Search warehouses" placeholder="Search name, code, branch…" value={warehouseSearch} onChange={(e) => setWarehouseSearch(e.target.value)} /></div>
        <div className="inv-chips" role="group" aria-label="Filter warehouses by status">
          {["all", "active", "archived"].map((s) => <button key={s} className="inv-chip" type="button" aria-pressed={warehouseStatus === s} onClick={() => setWarehouseStatus(s)}>{s === "all" ? "All" : label(s)}</button>)}
        </div>
        {(can("warehouse.manage") || canManage) && <div className="inv-toolbar-end"><button className="button button-primary" onClick={() => setShowWarehouseForm((v) => !v)}>{showWarehouseForm ? "Close" : "New warehouse"}</button></div>}
      </div>

      {showWarehouseForm && <form className="inv-form" onSubmit={createWarehouse}>
        <div className="inv-form-head"><div><p className="eyebrow">NEW WAREHOUSE</p><h3>Add a storage location.</h3><p>Every warehouse belongs to one branch and has a short, unique code.</p></div></div>
        <div className="inv-form-body">
          <div className="form-grid">
            <label>Name<input required value={wName} onChange={(e) => setWName(e.target.value)} placeholder="Main Store" /></label>
            <label>Code<input required value={wCode} onChange={(e) => setWCode(e.target.value.toUpperCase())} placeholder="MAIN-01" pattern="^[A-Z0-9][A-Z0-9-]*$" /></label>
            <label>Branch<select required value={wBranch} onChange={(e) => setWBranch(e.target.value)}><option value="">Choose branch</option>{branches.map((b) => <option key={b.id} value={b.id}>{b.name}</option>)}</select></label>
            <label>Type<select value={wType} onChange={(e) => setWType(e.target.value)}><option value="warehouse">Warehouse</option><option value="store">Store</option><option value="cold_storage">Cold Storage</option></select></label>
            <label>Contact name <span className="field-optional">optional</span><input value={wContactName} onChange={(e) => setWContactName(e.target.value)} /></label>
            <label>Contact phone <span className="field-optional">optional</span><input value={wContactPhone} onChange={(e) => setWContactPhone(e.target.value)} /></label>
          </div>
        </div>
        <div className="inv-form-foot"><button className="button button-primary" type="submit" disabled={busy}>{busy ? "Saving…" : "Add warehouse"}</button></div>
      </form>}

      <section className="inv-panel">
        <PanelHeading eyebrow="WAREHOUSES" title="Storage locations." note="Transfers move stock between these locations." count={`${visibleWarehouses.length} location${visibleWarehouses.length === 1 ? "" : "s"}`} />
        {warehouses.length === 0 && <Empty title="No warehouses yet" note="Add your first storage location linked to a branch." />}
        {warehouses.length > 0 && visibleWarehouses.length === 0 && <Empty title="No matching locations" note="Clear the search or status filter to see every warehouse." />}
        {visibleWarehouses.length > 0 && <div className="inv-list">
          {visibleWarehouses.map((w) => <article className="inv-row" key={w.id}>
            <div className="inv-mark">{mark(w.code, 3)}</div>
            <div className="inv-main">
              <div className="inv-title"><h3>{w.name}<span className="inv-code"> · {w.code}</span></h3></div>
              <div className="inv-tags">
                <span className="inv-tag">{w.branch_name}</span>
                <span className="inv-tag">{label(w.warehouse_type)}</span>
                {w.contact_name && <span className="inv-tag">{w.contact_name}</span>}
                {w.contact_phone && <span className="inv-tag">{w.contact_phone}</span>}
              </div>
            </div>
            <div className="inv-row-end">
              <div className="inv-actions">
                <StatusBadge status={w.status} />
                {(can("warehouse.manage") || canManage) && <button className="text-control" disabled={busy} onClick={() => void toggleWarehouseStatus(w)}>{w.status === "active" ? "Archive" : "Reactivate"}</button>}
              </div>
            </div>
          </article>)}
        </div>}
      </section>
    </div>}

    {/* ── TRANSFERS ─────────────────────────────────────────────── */}
    {tab === "Transfers" && <div className="inv-stack">
      <div className="inv-stats">
        <div className="inv-stat is-dark"><p className="eyebrow">IN TRANSIT</p><strong>{transfers.filter((t) => t.status === "handover_for_transit").length}</strong><small>Dispatched, waiting to be received</small></div>
        <div className="inv-stat"><p className="eyebrow">AWAITING DISPATCH</p><strong>{transfers.filter((t) => t.status === "created").length}</strong><small>Created but not handed to a driver</small></div>
        <div className="inv-stat"><p className="eyebrow">RECEIVED</p><strong>{transfers.filter((t) => t.status === "received").length}</strong><small>Completed movements</small></div>
      </div>

      <div className="inv-toolbar">
        <div className="inv-search"><input type="search" aria-label="Search transfers" placeholder="Search number, warehouse, driver…" value={transferSearch} onChange={(e) => setTransferSearch(e.target.value)} /></div>
        <div className="inv-chips" role="group" aria-label="Filter transfers by status">
          {["all", "created", "handover_for_transit", "received", "cancelled"].map((s) => <button key={s} className="inv-chip" type="button" aria-pressed={tfStatusFilter === s} onClick={() => setTFStatusFilter(s)}>{s === "all" ? "All" : label(s)}</button>)}
        </div>
        {(can("transfer.manage") || canManage) && <div className="inv-toolbar-end"><button className="button button-primary" onClick={() => setShowTFForm((v) => !v)}>{showTFForm ? "Close" : "New transfer"}</button></div>}
      </div>

      {showTFForm && <form className="inv-form" onSubmit={createTransfer}>
        <div className="inv-form-head"><div><p className="eyebrow">NEW TRANSFER</p><h3>Move stock between warehouses.</h3><p>Source stock is deducted on dispatch and added again when the destination confirms receipt.</p></div></div>
        <div className="inv-form-body">
          {activeWarehouses.length < 2 && <Empty title="Two active warehouses needed" note="Add a second active warehouse on the Warehouses tab before creating a transfer." />}
          <div className="form-grid">
            <label>Source warehouse<select required value={tfSource} onChange={(e) => setTFSource(e.target.value)}><option value="">Choose source</option>{activeWarehouses.map((w) => <option key={w.id} value={w.id}>{w.name} ({w.code})</option>)}</select></label>
            <label>Destination warehouse<select required value={tfDest} onChange={(e) => setTFDest(e.target.value)}><option value="">Choose destination</option>{activeWarehouses.filter((w) => w.id !== tfSource).map((w) => <option key={w.id} value={w.id}>{w.name} ({w.code})</option>)}</select></label>
            <label className="field-wide">Notes <span className="field-optional">optional</span><input value={tfNotes} onChange={(e) => setTFNotes(e.target.value)} placeholder="Vehicle, urgency, handling notes" /></label>
          </div>
          <div className="inv-form-section">
            <div className="inv-form-section-head"><p className="eyebrow">ITEMS TO TRANSFER</p><span>Quantities are deducted from the source warehouse.</span></div>
            <div className="inv-lines">
              {tfLines.map((line, i) => <div key={i} className="inv-line inv-line-2">
                <label>Product<select required value={line.product_id} onChange={(e) => { const next = [...tfLines]; next[i] = { ...next[i], product_id: e.target.value }; setTFLines(next); }}><option value="">Choose product</option>{activeProducts.map((p) => <option key={p.id} value={p.id}>{p.name}</option>)}</select></label>
                <label>Quantity<input required type="number" min="0.001" step="0.001" value={line.quantity_sent} onChange={(e) => { const next = [...tfLines]; next[i] = { ...next[i], quantity_sent: e.target.value }; setTFLines(next); }} /></label>
                <button type="button" className="inv-line-remove" aria-label={`Remove line ${i + 1}`} disabled={tfLines.length === 1} onClick={() => setTFLines(tfLines.filter((_, j) => j !== i))}>&times;</button>
              </div>)}
            </div>
            <div><button type="button" className="button button-secondary" onClick={() => setTFLines([...tfLines, { product_id: "", quantity_sent: "1" }])}>Add line</button></div>
          </div>
        </div>
        <div className="inv-form-foot"><button className="button button-primary" type="submit" disabled={busy || !tfSource || !tfDest || !tfLines.some((l) => l.product_id)}>{busy ? "Creating…" : "Create transfer"}</button></div>
      </form>}

      <section className="inv-panel">
        <PanelHeading eyebrow="TRANSFERS" title="Inter-warehouse movements." note="Open a transfer to dispatch it, check the goods in, or print the handover form." count={`${visibleTransfers.length} transfer${visibleTransfers.length === 1 ? "" : "s"}`} />
        {transfers.length === 0 && <Empty title="No transfers yet" note="Create a transfer to move stock between warehouses." />}
        {transfers.length > 0 && visibleTransfers.length === 0 && <Empty title="No matching transfers" note="Clear the search or status filter to see every transfer." />}
        {visibleTransfers.length > 0 && <div className="inv-list">
          {visibleTransfers.map((tf) => <article
            className="inv-row is-clickable"
            key={tf.id}
            role="button"
            tabIndex={0}
            onClick={() => void openTFDetail(tf.id)}
            onKeyDown={(e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); void openTFDetail(tf.id); } }}
          >
            <div className="inv-mark is-neutral">TF</div>
            <div className="inv-main">
              <div className="inv-title"><h3>{tf.source_warehouse_name} &rarr; {tf.destination_warehouse_name}</h3><span className="inv-code">{tf.transfer_number}</span></div>
              <div className="inv-tags">
                <span className="inv-tag">{tf.line_count} item{tf.line_count === 1 ? "" : "s"}</span>
                <span className="inv-tag">{tf.initiated_by_name}</span>
                {tf.driver_name && <span className="inv-tag">Driver: {tf.driver_name}</span>}
                <span className="inv-tag">{fmtDate(tf.created_at)}</span>
              </div>
            </div>
            <div className="inv-row-end">
              <div className="inv-actions"><StatusBadge status={tf.status} /><span className="text-control" aria-hidden="true">View &rarr;</span></div>
            </div>
          </article>)}
        </div>}
      </section>

      <Drawer open={showTFDrawer} onClose={() => setShowTFDrawer(false)} title={tfDetail?.transfer_number ?? "Transfer"} subtitle="INVENTORY TRANSFER" width={680}
        footer={tfDetail && <div className="inv-actions" style={{ justifyContent: "flex-end", width: "100%" }}>
          <button className="button button-secondary" onClick={printTransfer}>Print form</button>
          {tfDetail.status !== "received" && tfDetail.status !== "cancelled" && (can("transfer.manage") || canManage) && <button className="button button-danger" disabled={busy} onClick={() => void cancelTransfer()}>Cancel transfer</button>}
        </div>}>
        {tfDetail && <div className="inv-detail transfer-detail-print">
          <div className="inv-detail-head">
            <StatusBadge status={tfDetail.status} />
            <span className="inv-count">{tfDetail.lines.length} line{tfDetail.lines.length === 1 ? "" : "s"}</span>
          </div>

          <ol className="inv-track">
            <li className={transferStage(tfDetail.status) > 1 ? "is-done" : "is-current"}><b>Created</b><small>{fmtDate(tfDetail.created_at)}</small></li>
            <li className={transferStage(tfDetail.status) > 2 ? "is-done" : transferStage(tfDetail.status) === 2 ? "is-current" : ""}><b>Dispatched</b><small>{tfDetail.handed_over_at ? fmtDate(tfDetail.handed_over_at) : "Not yet"}</small></li>
            <li className={tfDetail.status === "received" ? "is-done" : ""}><b>Received</b><small>{tfDetail.received_at ? fmtDate(tfDetail.received_at) : "Not yet"}</small></li>
            <li className={tfDetail.status === "cancelled" ? "is-current" : ""}><b>Cancelled</b><small>{tfDetail.cancelled_at ? fmtDate(tfDetail.cancelled_at) : "—"}</small></li>
          </ol>

          <div className="inv-facts">
            <div className="inv-fact"><span>From</span><strong>{tfDetail.source_warehouse_name} ({tfDetail.source_warehouse_code})<br />{tfDetail.source_branch_name}</strong></div>
            <div className="inv-fact"><span>To</span><strong>{tfDetail.dest_warehouse_name} ({tfDetail.dest_warehouse_code})<br />{tfDetail.dest_branch_name}</strong></div>
            <div className="inv-fact"><span>Initiated by</span><strong>{tfDetail.initiated_by_name}</strong></div>
            <div className="inv-fact"><span>Driver</span><strong>{tfDetail.driver_name ?? "—"}{tfDetail.driver_phone ? ` · ${tfDetail.driver_phone}` : ""}</strong></div>
            {tfDetail.handed_over_by_name && <div className="inv-fact"><span>Dispatched by</span><strong>{tfDetail.handed_over_by_name}</strong></div>}
            {tfDetail.received_by_name && <div className="inv-fact"><span>Received by</span><strong>{tfDetail.received_by_name}</strong></div>}
            {tfDetail.cancelled_by_name && <div className="inv-fact is-wide"><span>Cancellation</span><strong>{tfDetail.cancelled_by_name} · {tfDetail.cancel_reason ?? "No reason recorded"}</strong></div>}
            {tfDetail.notes && <div className="inv-fact is-wide"><span>Notes</span><strong>{tfDetail.notes}</strong></div>}
          </div>

          <div className="inv-tablewrap">
            <table className="inv-table">
              <thead><tr><th>Product</th><th>SKU</th><th className="num">Sent</th><th className="num">Received</th><th>Condition</th><th>Checked by</th></tr></thead>
              <tbody>
                {tfDetail.lines.map((l) => <tr key={l.id}>
                  <td>{l.product_name}</td>
                  <td className="code">{l.sku ?? "—"}</td>
                  <td className="num">{l.quantity_sent} {l.unit}</td>
                  <td className="num">{l.quantity_received ?? "—"}</td>
                  <td>{l.condition ? label(l.condition) : "—"}</td>
                  <td>{l.checked_by_name ? `${l.checked_by_name} · ${fmtDate(l.checked_at)}` : "—"}</td>
                </tr>)}
              </tbody>
            </table>
          </div>

          <div className="print-only" style={{ marginTop: 32 }}>
            <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 24, marginTop: 24 }}>
              <div><div style={{ borderBottom: "1px solid #000", height: 32 }} /><small>Prepared by (sign)</small></div>
              <div><div style={{ borderBottom: "1px solid #000", height: 32 }} /><small>Dispatched by (sign)</small></div>
              <div><div style={{ borderBottom: "1px solid #000", height: 32 }} /><small>Driver / Rider (sign)</small></div>
              <div><div style={{ borderBottom: "1px solid #000", height: 32 }} /><small>Received by (sign)</small></div>
            </div>
            <p style={{ marginTop: 16, fontSize: "0.75rem", opacity: 0.6 }}>Printed by {session?.user?.display_name ?? "—"} on {new Date().toLocaleString()}</p>
          </div>

          {tfDetail.status === "created" && (can("transfer.manage") || canManage) && <div className="no-print inv-form-section">
            <div className="inv-form-section-head"><p className="eyebrow">HANDOVER TO DRIVER</p><span>Dispatch deducts the quantities from the source warehouse.</span></div>
            <div className="inv-inline-form">
              <label>Driver name<input required value={handoverName} onChange={(e) => setHandoverName(e.target.value)} placeholder="Rider name" /></label>
              <label>Driver phone <span className="field-optional">optional</span><input value={handoverPhone} onChange={(e) => setHandoverPhone(e.target.value)} /></label>
              <button className="button button-primary" disabled={busy || !handoverName} onClick={() => void handoverTransfer()}>{busy ? "Dispatching…" : "Dispatch"}</button>
            </div>
          </div>}

          {tfDetail.status === "handover_for_transit" && (can("transfer.manage") || canManage) && <div className="no-print inv-form-section">
            <div className="inv-form-section-head"><p className="eyebrow">RECEIVING CHECKLIST</p><span>Record what actually arrived, line by line.</span></div>
            <div className="inv-lines">
              {receiveLines.map((rl, i) => {
                const line = tfDetail.lines.find((l) => l.id === rl.line_id);
                return <div className="inv-check" key={rl.line_id}>
                  <span className="inv-check-name">{line?.product_name ?? "Line"}<small>{line ? `${line.quantity_sent} ${line.unit} sent` : ""}</small></span>
                  <label>Qty received<input type="number" min="0" step="0.001" value={rl.quantity_received} onChange={(e) => { const next = [...receiveLines]; next[i] = { ...next[i], quantity_received: e.target.value }; setReceiveLines(next); }} /></label>
                  <label>Condition<select value={rl.condition} onChange={(e) => { const next = [...receiveLines]; next[i] = { ...next[i], condition: e.target.value }; setReceiveLines(next); }}><option value="good">Good</option><option value="damaged">Damaged</option><option value="short">Short</option></select></label>
                  <label>Notes<input value={rl.notes} onChange={(e) => { const next = [...receiveLines]; next[i] = { ...next[i], notes: e.target.value }; setReceiveLines(next); }} placeholder="Optional" /></label>
                </div>;
              })}
            </div>
            <div><button className="button button-primary" disabled={busy} onClick={() => void receiveTransfer()}>{busy ? "Receiving…" : "Confirm received"}</button></div>
          </div>}
        </div>}
      </Drawer>

      <style>{`
        @media print {
          body > *:not(.drawer-scrim) { display: none !important; }
          .drawer-scrim { position: static !important; background: none !important; }
          .drawer-panel { position: static !important; width: 100% !important; box-shadow: none !important; overflow: visible !important; }
          .drawer-close, .no-print { display: none !important; }
          .print-only { display: block !important; }
        }
        @media screen { .print-only { display: none; } }
      `}</style>
    </div>}
  </main>;
}
