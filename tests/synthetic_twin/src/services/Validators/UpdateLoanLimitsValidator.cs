namespace Toolshed.Lending.Validators;

public class UpdateLoanLimitsValidator : AbstractValidator<UpdateLoanLimitsCommand>
{
    public UpdateLoanLimitsValidator()
    {
        RuleFor(x => x.MaxLoans).InclusiveBetween(0, 10);
        RuleFor(x => x.LoanDays).GreaterThan(0).LessThanOrEqualTo(60);
        RuleFor(x => x.ItemId).NotEmpty();
    }
}
