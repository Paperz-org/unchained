"""A shop in one file: `unchained run`."""

from collections.abc import AsyncGenerator, Generator
from typing import Annotated

from django.db import models, transaction
from django.db.models import QuerySet
from django.http import HttpRequest

from unchained import BaseState, Depends, Header, HttpError, Router, Schema, StateDependency, Unchained, paginate


class Shared(BaseState):
    currency: str


app = Unchained(
    title="Shop",
    version="2.0",
    state=Shared(),
    EXTRA_APPS=["reviews"],
    MIDDLEWARE=lambda default: [*default, "reviews.middleware.powered_by"],
)


@app.admin(list_display=["name"])
class Customer(models.Model):
    name = models.CharField(max_length=50)
    token = models.CharField(max_length=50, unique=True)


@app.admin
class Product(models.Model):
    name = models.CharField(max_length=50, unique=True)
    price = models.DecimalField(max_digits=8, decimal_places=2)
    seller = models.ForeignKey(Customer, on_delete=models.PROTECT, related_name="products")


class CustomerIn(Schema):
    name: str
    token: str


class CustomerOut(Schema):
    id: int
    name: str


@app.lifespan
async def lifespan() -> AsyncGenerator[None]:
    app.state.currency = "EUR"
    yield


def one_transaction() -> Generator[None]:
    with transaction.atomic():
        yield


def current_customer(x_token: Header[str]) -> Customer:
    customer = Customer.objects.filter(token=x_token).first()
    if customer is None:
        raise HttpError(401, "Who are you?")
    return customer


Me = Annotated[Customer, Depends(current_customer)]


def my_products(me: Me) -> QuerySet[Product]:
    return Product.objects.filter(seller=me)


@app.post("/customers", status_code=201, response=CustomerOut)
def sign_up(payload: CustomerIn, _: Annotated[None, Depends(one_transaction)]) -> Customer:
    return Customer.objects.create(**payload.dict())


@app.get("/customers", response=list[CustomerOut])
@paginate
def customers(search: str = "") -> QuerySet[Customer]:
    return Customer.objects.filter(name__contains=search).order_by("name")


@app.get("/me", response=CustomerOut)
def me(me: Me) -> Customer:
    return me


# what is for sale, for everyone; and what I sell, only for me
app.crud(Product, operations="R")
app.crud(Product, "/me/products", queryset=my_products, tags=["me"])

prices = Router(tags=["prices"])


@prices.get("/{product_id}")
async def price(product_id: int, state: StateDependency[Shared], double: bool = False) -> dict[str, str]:
    product = await Product.objects.aget(id=product_id)
    # twice the price, for two
    return {"price": f"{product.price * (2 if double else 1)} {state.currency}"}


app.include_router(prices, "/prices")
app.include_router("reviews.api.router", "/reviews")


@app.exception_handler(Product.DoesNotExist)
def no_product(request: HttpRequest, error: Exception) -> object:
    return app.api.create_response(request, {"detail": "No such product"}, status=404)


@app.route("/")
def home(request: HttpRequest) -> str:
    return f"<h1>{Product.objects.count()} products</h1>"
