from unchained import Router

from .models import Review

router = Router()
router.crud(Review, "/", operations="CR")
