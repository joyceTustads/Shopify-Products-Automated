"""GraphQL documents for the Shopify Admin API (written against 2026-10).

If Shopify deprecates a field, change it here only.
"""

PRODUCT_FIELDS = """
  id title handle descriptionHtml vendor productType tags status publishedAt
  seo { title description }
  options { name optionValues { name } }
  metafields(first: 50) { nodes { namespace key value } }
  collections(first: 50) { nodes { id title handle ruleSet { appliedDisjunctively } } }
  resourcePublications(first: 50) { nodes { isPublished publication { id } } }
  media(first: 50) {
    nodes { id alt mediaContentType ... on MediaImage { image { url width height } } }
  }
  variants(first: 100) {
    nodes { id title sku price selectedOptions { name value } media(first: 5) { nodes { id } } }
  }
"""

ARCHIVED_PRODUCTS = f"""
query ArchivedProducts($cursor: String) {{
  products(first: 25, after: $cursor, query: "status:archived") {{
    pageInfo {{ hasNextPage endCursor }}
    nodes {{ {PRODUCT_FIELDS} }}
  }}
}}
"""

PRODUCT_BY_ID = f"""
query ProductById($id: ID!) {{
  product(id: $id) {{ {PRODUCT_FIELDS} }}
}}
"""

PRODUCT_ID_BY_HANDLE = """
query ProductIdByHandle($handle: String!) {
  productByIdentifier(identifier: { handle: $handle }) { id }
}
"""

COLLECTIONS = """
query Collections($cursor: String) {
  collections(first: 250, after: $cursor) {
    pageInfo { hasNextPage endCursor }
    nodes { id title handle ruleSet { appliedDisjunctively } }
  }
}
"""

PUBLICATIONS = """
query Publications {
  publications(first: 50) { nodes { id name } }
}
"""

URL_REDIRECTS_BY_PATH = """
query RedirectsByPath($query: String!) {
  urlRedirects(first: 10, query: $query) { nodes { id path target } }
}
"""

# ---- mutations (sent once, never retried blindly) ------------------------------------------

PRODUCT_UPDATE = """
mutation ProductUpdate($product: ProductUpdateInput!) {
  productUpdate(product: $product) { product { id } userErrors { field message } }
}
"""

PUBLISHABLE_PUBLISH = """
mutation Publish($id: ID!, $input: [PublicationInput!]!) {
  publishablePublish(id: $id, input: $input) { userErrors { field message } }
}
"""

COLLECTION_CREATE = """
mutation CollectionCreate($input: CollectionInput!) {
  collectionCreate(input: $input) { collection { id title handle } userErrors { field message } }
}
"""

COLLECTION_ADD_PRODUCTS = """
mutation CollectionAddProducts($id: ID!, $productIds: [ID!]!) {
  collectionAddProducts(id: $id, productIds: $productIds) { collection { id } userErrors { field message } }
}
"""

VARIANTS_BULK_UPDATE = """
mutation VariantMedia($productId: ID!, $variants: [ProductVariantsBulkInput!]!) {
  productVariantsBulkUpdate(productId: $productId, variants: $variants) {
    productVariants { id } userErrors { field message }
  }
}
"""

URL_REDIRECT_CREATE = """
mutation RedirectCreate($urlRedirect: UrlRedirectInput!) {
  urlRedirectCreate(urlRedirect: $urlRedirect) { urlRedirect { id } userErrors { field message } }
}
"""
