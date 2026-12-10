namespace Toolshed.Lending.Controllers;

[ApiController]
[Route("api/reservations")]
public class ReservationsController : ControllerBase
{
    [HttpDelete("{id}")]
    public IActionResult Delete(string id) => NoContent();
}
