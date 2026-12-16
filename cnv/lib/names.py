"""
Guess whether a one-word NPC name is a traditional girl's name.

Used only for background NPCs the game data doesn't list (pedestrians such as
"Lynetta"), where the name is all we have to go on.
"""
import os

# Common and traditional girls' names.  Add to this freely.
FEMALE_NAMES = set("""
abigail ada adele adeline adrienne agatha agnes aileen aimee alana alexandra
alexis alice alicia alison allison alma alyssa amanda amber amelia amy
anastasia andrea angela angelica angelina angie anita ann anna annabel
annabelle anne annette annie antoinette april ariel arlene ashley astrid
audrey aurora ava barbara beatrice becky belinda bella bernadette bernice
bertha beth bethany betsy betty beverly bianca blanche bonnie brenda bridget
brittany brooke caitlin camille candace candice carla carmen carol carole
caroline carolyn carrie cassandra catherine cathy cecilia celeste celia
charlene charlotte chelsea cheryl chloe christina christine christy cindy
claire clara clarissa claudia colleen connie constance cora cordelia corinne
courtney crystal cynthia daisy danielle daphne darlene dawn deanna debbie
deborah debra delia delilah denise desiree diana diane dianne dolores donna
dora doreen doris dorothy edith edna eileen elaine eleanor elena elise eliza
elizabeth ella ellen eloise elsa elsie emily emma erica erika erin esther
ethel eunice eva eve evelyn faith faye felicia fiona florence frances
francesca francine gabriela gabrielle gail genevieve georgia geraldine
gertrude gina ginger gladys glenda gloria grace greta gretchen gwen
gwendolyn hannah harriet hazel heather heidi helen helena henrietta hilda
holly hope ida imogen ingrid irene iris irma isabel isabella isabelle ivy
jackie jacqueline jane janet janice jasmine jean jeanette jeanne jeannette
jenna jennifer jenny jessica jill joan joanna joanne jocelyn jodi jodie
josephine joy joyce juanita judith judy julia juliana julie juliet june
justine karen karla kim kate katharine katherine kathleen kathryn kathy katie
katrina kay kayla kelly kendra kimberly kirsten krista kristen kristin
kristina kristine lana laura lauren laurie laverne leah leanne leila lena
lenora leona leslie leticia lila lillian lily linda lindsay lindsey lisa
liza lois lola lora loretta lori lorna lorraine louisa louise lucia lucille
lucinda lucy luisa lydia lynda lynette lynn lynne lynnette mabel madeline
madeleine mae magdalena maggie mandy marcia margaret margarita margie
margot marguerite maria marian marianne marie marilyn marina marion marjorie
marlene marsha martha mary maryann matilda maude maureen mavis maxine may
megan melanie melinda melissa melody mercedes meredith mia michele michelle
mildred millie mindy minnie miranda miriam molly mona monica monique muriel
myra myrtle nadia nadine nancy naomi natalie natasha nell nellie nicole
nina nora noreen norma odette olga olive olivia opal ophelia paige pamela
patrice patricia patsy patty paula paulette pauline pearl peggy penelope
penny phoebe phyllis polly priscilla prudence rachel ramona rebecca regina
renee rhonda rita roberta robin robyn rochelle rosa rosalie rosalind
rosalyn rose roseanne rosemarie rosemary rosie roxanne ruby ruth sabrina
sadie sally samantha sandra sandy sara sarah selena selma serena shannon
sharon shauna sheila shelby shelley shelly sheri sherri sherry shirley
sienna silvia simone sofia sonia sonja sonya sophia sophie stacey stacy
stella stephanie sue susan susanna susannah susie suzanne sybil sylvia
tabitha tamara tammy tanya tara teresa teri terri tessa thelma theresa
tiffany tina tracey traci tracy tricia trudy ursula valerie vanessa velma
vera veronica vicki vickie vicky victoria viola violet virginia vivian
vivien wanda wendy whitney wilhelmina wilma winifred winnie yolanda yvette
yvonne zelda zoe
""".split())

# Men's names that the endings below would otherwise catch.
MALE_NAMES = set("""
aidan alan allan allen andre archie arnie augustine barnie benjamin bernie
bertie bobbie brendan brian bruce calvin charlie christian colin constantine
damian dana darren dave devin dustin eddie edwin eli elijah ellis ezra
franklin freddie gavin george gene glen glenn hadrian ian irvin isaiah
jamie jeremiah jesse joaquin johnnie jonah joshua julian justin kevin
laurie lee luca lucian luka marvin martin melvin mustafa nehemiah nikita
noah obadiah owen quentin ronnie sasha sebastian stevie tobias tommie
valentine vivian wayne willie zachariah zeke
""".split()) - {"dana", "laurie", "sasha", "vivian", "jamie"}

# Endings that usually mean a girl's name in English.
FEMALE_ENDINGS = (
    "a", "ette", "elle", "ella", "ina", "een",
    "lyn", "lynn", "lynne", "anne", "cia", "issa", "essa",
)

# One-word titles and creatures that end like a girl's name but aren't one.
NOT_NAMES = set("""
anathema barracuda chimera cobra hydra lava tarantula tundra mantra
gorgona piranha hyena cicada mafia yakuza ninja militia vendetta
""".split())


# Words in front of a name that say nothing about gender.
TITLES = set("""
officer detective agent special doctor dr professor prof captain capt
sergeant sgt lieutenant lt major general colonel commander corporal private
admiral marshal warden judge dean director nurse councilor councilman
mayor senator reporter the old young
""".split())


# The 1990 US Census first names, which City of Heroes draws its walking
# civilians' names from ("Marhta" and "Majorie" are on them, misspelled as in
# the game): name -> (percent of women, percent of men).
CENSUS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "census_first_names.txt")
_census = None
# Words on the Census lists that are more often an NPC's one-word title.
NOT_CENSUS_NAMES = set("""
alpha omega echo nova moon sun winter golden in page liberty america coral
emerald fairy desire gale bell crystal jade ruby scarlet princess queen
lady miss terra
""".split())


def census_gender(word):
    """ "Marhta" -> "Female"; None when the Census lists don't have it."""
    global _census
    if _census is None:
        _census = {}
        try:
            with open(CENSUS_FILE, encoding="utf-8") as handle:
                for line in handle:
                    if line.startswith("#") or not line.strip():
                        continue
                    name, female, male = line.split()
                    _census[name.lower()] = (float(female), float(male))
        except OSError:
            pass
    word = (word or "").strip().lower()
    if word in NOT_CENSUS_NAMES or word not in _census:
        return None
    female, male = _census[word]
    return "Female" if female > male else "Male"


def looks_like_girls_name(name):
    """
    True when `name` is a single word that is, or is shaped like, a
    traditional girl's name.  Titles and descriptions ("Tactician",
    "Master of Agony") are never names.
    """
    if not name:
        return False

    words = [w.strip(".,").lower() for w in name.split()]
    if len(words) > 1:
        # "Officer Wendy", "Dr. Susan Park": go by the first word that isn't
        # a title, and only if it is on the list (no guessing from endings).
        for word in words:
            if word in TITLES:
                continue
            return word in FEMALE_NAMES
        return False

    word = name.strip().lower()
    if not word.isalpha() or len(word) < 3:
        return False

    if word in NOT_NAMES:
        return False
    # a walking civilian: the Census lists say which it more often is
    census = census_gender(word)
    if census:
        return census == "Female"
    if word in FEMALE_NAMES:
        return True
    if word in MALE_NAMES or word in NOT_NAMES:
        return False

    # a made-up or unusual name: go by its ending
    return word.endswith(FEMALE_ENDINGS)
